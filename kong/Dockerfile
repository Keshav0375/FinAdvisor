# kong:3.9.5 multi-arch index (linux/amd64, linux/arm64/v8). HEALTHCHECK and STOPSIGNAL come from it.
FROM kong:3.9.5@sha256:f39e2df1b00f104c8c430f423e6753b669a901da7bb420803524dafdf6594683
# CVE-2026-150246: no rebuilt 3.9.5 image has the fixed login and passwd yet (2026-12-30).
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade login passwd \
    && rm -rf /var/lib/apt/lists/*
USER kong
COPY --chmod=0755 entrypoint.sh /opt/kong/entrypoint.sh
COPY --chmod=0644 kong.yml.tmpl /opt/kong/kong.yml.tmpl
# 0755, not 0644: --chmod also applies to the folder that COPY creates.
COPY --chmod=0755 plugins/langfuse-tracer /usr/local/share/lua/5.1/kong/plugins/langfuse-tracer
ENV KONG_DATABASE=off \
    KONG_PLUGINS=bundled,langfuse-tracer \
    KONG_PROXY_LISTEN=0.0.0.0:8000 \
    KONG_ADMIN_LISTEN=off \
    KONG_STATUS_LISTEN=0.0.0.0:8100 \
    KONG_PROXY_ACCESS_LOG=off \
    KONG_NGINX_HTTP_CLIENT_MAX_BODY_SIZE=1m \
    KONG_NGINX_HTTP_CLIENT_BODY_BUFFER_SIZE=1m \
    KONG_NGINX_PROXY_PROXY_SSL_VERIFY=on \
    KONG_NGINX_PROXY_PROXY_SSL_TRUSTED_CERTIFICATE=/etc/ssl/certs/ca-certificates.crt \
    KONG_NGINX_PROXY_PROXY_SSL_VERIFY_DEPTH=5 \
    KONG_ANONYMOUS_REPORTS=off \
    KONG_NGINX_LOCATION_ERROR_LOG="logs/error.log crit"
ENTRYPOINT ["/opt/kong/entrypoint.sh"]
