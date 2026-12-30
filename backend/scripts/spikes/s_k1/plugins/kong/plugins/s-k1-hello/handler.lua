-- Spike S-K1 (E2-T1): can a custom plugin read `usage` from a stream without holding it back?
local cjson = require("cjson.safe")

local Handler = { PRIORITY = 760, VERSION = "0.1.0" } -- runs after ai-proxy (770)

function Handler:body_filter(_)
  local chunk = ngx.arg[1]            -- read only: never assign ngx.arg, never get_raw_body
  if not chunk or chunk == "" then return end
  local buf = (kong.ctx.plugin.tail or "") .. chunk
  for line in buf:gmatch("([^\n]*)\n") do
    local data = line:match("^data:%s*(.-)\r?$")
    local obj = data and cjson.decode(data)
    local u = type(obj) == "table" and obj.usage
    if type(u) == "table" then       -- "usage": null decodes to a truthy userdata
      local d = type(u.prompt_tokens_details) == "table" and u.prompt_tokens_details or {}
      kong.log.notice("s-k1 usage prompt_tokens=", u.prompt_tokens,
        " completion_tokens=", u.completion_tokens,
        " cache_write_tokens=", d.cache_write_tokens)
    end
  end
  kong.ctx.plugin.tail = buf:match("[^\n]*$")
end

return Handler
