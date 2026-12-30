local typedefs = require "kong.db.schema.typedefs"

return {
  name = "langfuse-tracer",
  fields = {
    { protocols = typedefs.protocols_http },
    { config = { type = "record", fields = {
      { route = { type = "string", required = true } },
      { model = { type = "string", required = true } },
      { price_in = { type = "number", required = true, between = { 0, 1000 } } },
      { price_cached_in = { type = "number", required = true, between = { 0, 1000 } } },
      { price_out = { type = "number", required = true, between = { 0, 1000 } } },
      -- The entrypoint renders all three or none; none means no export.
      { langfuse_host = { type = "string" } },
      { public_key = { type = "string", referenceable = true, encrypted = true } },
      { secret_key = { type = "string", referenceable = true, encrypted = true } },
    } } },
  },
}
