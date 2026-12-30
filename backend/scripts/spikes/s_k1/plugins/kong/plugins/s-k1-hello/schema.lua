local typedefs = require "kong.db.schema.typedefs"
return {
  name = "s-k1-hello",
  fields = {
    { protocols = typedefs.protocols_http },
    { config = { type = "record", fields = {
      { log_prefix = { type = "string", default = "s-k1" } },
    } } },
  },
}
