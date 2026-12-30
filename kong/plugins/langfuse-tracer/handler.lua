-- One Langfuse generation for every /llm/* call, with no request or response text (E2-T15, ADR-054).
-- No log line here holds a value of the call, of the config or of the Langfuse reply.
local cjson = require("cjson.safe")
local inflate_gzip = require("kong.tools.gzip").inflate_gzip
local get_rand_bytes = require("kong.tools.rand").get_rand_bytes
local to_hex = require("resty.string").to_hex
local Queue = require("kong.tools.queue")
local http = require("resty.http")

-- `usage` is at the end of a plain reply. A gzip reply is kept whole up to MAX_GZIP.
local TAIL = 4 * 1024
local MAX_GZIP = 8 * 1024 * 1024
-- Kong's default queue limits, with the batch size of the bundled opentelemetry plugin.
local QUEUE = { name = "langfuse-tracer", log_tag = "langfuse-tracer",
  max_batch_size = 200, max_coalescing_delay = 1, max_entries = 10000,
  max_retry_time = 60, initial_retry_delay = 0.01, max_retry_delay = 60, concurrency_limit = 1 }
-- Records that a full queue pushed out, printed with the next batch.
local dropped = 0

-- After key-auth, rate-limiting, request-transformer and ai-proxy (770): a call that one of them
-- refuses is not a model call.
local Handler = { PRIORITY = 760, VERSION = "0.1.0" }

local function traceparent(value)
  local trace, parent = (value or ""):match("^00%-([0-9a-f]+)%-([0-9a-f]+)%-[0-9a-f][0-9a-f]$")
  if trace and #trace == 32 and #parent == 16 and trace:find("[^0]") and parent:find("[^0]") then
    return trace, parent
  end
end

-- Not caught on purpose: a 500 is better than an X-FA-* header that reaches OpenAI.
function Handler:access(_)
  local ctx, xfa = kong.ctx.plugin, {}
  -- 0: every header, not only the first 100.
  for name, value in pairs(ngx.req.get_headers(0)) do
    if name:find("^x[-_]fa[-_]") then
      kong.service.request.clear_header(name)
      if type(value) == "string" and #value <= 128 and value:find("^[%w._:-]+$") then
        xfa[name] = value
      end
    end
  end
  ctx.call = true
  ctx.sampled = xfa["x-fa-trace-sample"] ~= "0"
  ctx.request_id = xfa["x-fa-request-id"]
  ctx.prompt_version = xfa["x-fa-prompt-version"]
  ctx.tenant = xfa["x-fa-tenant-hash"]
  ctx.trace_id, ctx.parent_id = traceparent(kong.request.get_header("traceparent"))
end

local function keep(ctx, chunk)
  if chunk == "" then return end
  if not ctx.first_chunk_at then
    ngx.update_time()
    ctx.first_chunk_at = ngx.now()
    ctx.gzip = kong.response.get_header("Content-Encoding") == "gzip"
  end
  local buf = (ctx.buf or "") .. chunk
  if not ctx.gzip then
    buf = buf:sub(-TAIL)
  elseif #buf > MAX_GZIP then
    ctx.overflow, buf = true, nil
  end
  ctx.buf = buf
end

-- ngx.arg is never assigned, and nothing may raise: the client would get no reply.
function Handler:body_filter(_)
  local ctx = kong.ctx.plugin
  if not ctx.call or ctx.overflow then return end
  if not pcall(keep, ctx, ngx.arg[1]) then
    ctx.overflow, ctx.buf = true, nil
    kong.log.err("langfuse_tracer body_filter failed")
  end
end

local function usage_of(ctx)
  local body = ctx.buf
  if body and ctx.gzip then body = inflate_gzip(body) end
  if not body then return end
  local last
  for object in body:gmatch('"usage"%s*:%s*(%b{})') do last = object end
  local usage = last and cjson.decode(last)
  return type(usage) == "table" and usage or nil
end

local function num(value)
  return type(value) == "number" and value or nil
end

local function present(value)
  return value ~= nil and value ~= ""
end

local function post(conf, entries)
  local httpc = http.new()
  httpc:set_timeouts(1000, 5000, 5000)
  -- The error of request_uri is not used: it can name the host or echo the reply.
  local res = httpc:request_uri(conf.langfuse_host .. "/api/public/otel/v1/traces", {
    method = "POST", ssl_verify = true,
    body = '{"resourceSpans":[{"scopeSpans":[{"scope":{"name":"langfuse-tracer"},"spans":['
      .. table.concat(entries, ",") .. ']}]}]}',
    headers = { ["Content-Type"] = "application/json", ["x-langfuse-ingestion-version"] = "4",
      Authorization = "Basic " .. ngx.encode_base64(conf.public_key .. ":" .. conf.secret_key) } })
  if not res then return false, "export failed: no response" end
  local status = res.status
  -- Another 4xx is final: retrying a wrong key would hold every later batch back.
  if status >= 400 and status < 500 and status ~= 408 and status ~= 429 then
    kong.log.err("langfuse_drop reason=status_", status, " count=", #entries)
    return true
  end
  if status >= 300 then return false, "export failed: status " .. status end
  return true
end

-- The queue prints what this returns or throws, so it returns fixed text and never throws.
local function send(conf, entries)
  if dropped > 0 then
    kong.log.err("langfuse_drop reason=queue_full count=", dropped)
    dropped = 0
  end
  local called, ok, err = pcall(post, conf, entries)
  if not called then return false, "export failed: internal error" end
  return ok, err
end

local function attr(list, key, value)
  if value ~= nil then list[#list + 1] = { key = key, value = { stringValue = tostring(value) } } end
end

local function record(conf)
  local ctx = kong.ctx.plugin
  if not ctx.call or not ctx.sampled then return end
  if not (present(conf.langfuse_host) and present(conf.public_key) and present(conf.secret_key)) then
    return
  end
  local status = kong.response.get_status()
  -- Kong's own 413 for a chunked body comes after access: no model call was made.
  if status == 413 and kong.response.get_source() ~= "service" then return end
  ngx.update_time()
  local end_ms = math.floor(ngx.now() * 1000 + 0.5)
  local start_ms = math.floor(ngx.req.start_time() * 1000 + 0.5)

  local a = {}
  attr(a, "langfuse.observation.type", "generation")
  attr(a, "langfuse.observation.model.name", conf.model)
  local usage = usage_of(ctx) or {}
  local details = type(usage.prompt_tokens_details) == "table" and usage.prompt_tokens_details or {}
  local prompt, cached = num(usage.prompt_tokens), num(details.cached_tokens)
  local completion = num(usage.completion_tokens)
  if cached and prompt and cached > prompt then cached = nil end
  if prompt then
    local c = cached or 0
    attr(a, "langfuse.observation.usage_details",
      cjson.encode({ input = prompt - c, input_cached_tokens = cached, output = completion }))
    -- A cost is sent only when no unknown count could change it.
    if (cached or conf.price_cached_in == conf.price_in) and (completion or conf.price_out == 0) then
      local cost = { input = (prompt - c) * conf.price_in / 1e6,
        input_cached_tokens = cached and c * conf.price_cached_in / 1e6,
        output = completion and completion * conf.price_out / 1e6 }
      cost.total = cost.input + (cost.input_cached_tokens or 0) + (cost.output or 0)
      attr(a, "langfuse.observation.cost_details", cjson.encode(cost))
    end
  end
  if ctx.first_chunk_at then
    local ms = math.floor(ctx.first_chunk_at * 1000 + 0.5)
    attr(a, "langfuse.observation.completion_start_time",
      os.date("!%Y-%m-%dT%H:%M:%S", math.floor(ms / 1000)) .. string.format(".%03dZ", ms % 1000))
  end
  if status >= 400 then
    attr(a, "langfuse.observation.level", "ERROR")
    attr(a, "langfuse.observation.status_message", "HTTP " .. status)
  end
  attr(a, "langfuse.observation.metadata.http_status", status)
  attr(a, "langfuse.observation.metadata.request_id", ctx.request_id)
  attr(a, "langfuse.observation.metadata.prompt_version", ctx.prompt_version)
  attr(a, "langfuse.observation.metadata.tenant_hash", ctx.tenant)
  attr(a, "langfuse.observation.metadata.route", conf.route)

  -- The ids are made here, not in access, where a failure would fail the call.
  local entry = cjson.encode({ traceId = ctx.trace_id or to_hex(get_rand_bytes(16)),
    spanId = to_hex(get_rand_bytes(8)), parentSpanId = ctx.parent_id,
    name = "llm." .. conf.route, kind = 3,
    startTimeUnixNano = string.format("%.0f000000", start_ms),
    endTimeUnixNano = string.format("%.0f000000", end_ms),
    status = status >= 400 and { code = 2 } or nil,
    attributes = a })
  if Queue.is_full(QUEUE) then dropped = dropped + 1 end
  if not Queue.enqueue(QUEUE, send, conf, entry) then
    kong.log.err("langfuse_drop reason=enqueue_failed count=1")
  end
end

function Handler:log(conf)
  if not pcall(record, conf) then
    kong.log.err("langfuse_drop reason=internal count=1")
  end
end

return Handler
