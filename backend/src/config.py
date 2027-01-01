from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Values that mean "not filled in". Compared case-insensitively against the stripped secret.
# REPLACE_ME is the placeholder used by .env.example.
PLACEHOLDER_SECRETS = frozenset({"replace_me", "changeme", "change-me", "placeholder", "xxx"})

# Hosts where a plain-http LLM endpoint is allowed (local test servers); security floor, not a knob.
LOCAL_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Plain http to Kong (arch 06 6.6): this machine, the compose and kind service, an internal ALB.
KONG_HTTP_HOSTS = frozenset({"localhost", "kong"})
INTERNAL_ALB_HOST = re.compile(r"internal-[a-z0-9-]+\.[a-z0-9-]+\.elb\.amazonaws\.com")

# Cell ids prefix every new id (src/ids.py), so they hold no "_".
CELL_ID_PATTERN = r"[a-z0-9-]+"
DEFAULT_HOME_CELL = "use1-a"

MODEL_LIFECYCLE_SOURCE_URL = "https://platform.openai.com/docs/deprecations"


@dataclass(frozen=True)
class ModelLifecycle:
    model: str
    deprecated_since: date | None = None
    retires: date | None = None
    source: str = MODEL_LIFECYCLE_SOURCE_URL


# Allowlist of known model ids for the *_MODEL settings below (ADR-025 R6: allowlist in config).
# An id absent from this table is an `unknown` problem (arch 06 section 6.6: unknown ids fail).
# No retirement or deprecation date is recorded for these three; the table is a standing
# maintenance cost. src/model_lifecycle.py holds the logic.
LIFECYCLE_TABLE: dict[str, ModelLifecycle] = {
    row.model: row
    for row in (
        ModelLifecycle("gpt-6.1-terra"),
        ModelLifecycle("gpt-6-luna"),
        ModelLifecycle("gpt-6.2-sol"),
    )
}


def _env(name: str, **kwargs: Any) -> Any:
    """Field read from the upper-case environment variable `name`; errors name that variable."""
    return Field(validation_alias=name, **kwargs)


def _http_url(value: str, http_ok: Callable[[str], bool], allowed: str) -> str:
    # API keys are sent to some URLs and the token signing keys come from another, so all must be
    # https (http only where `http_ok` says so) and must not carry credentials. Messages never
    # echo the value.
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        raise ValueError("is not a valid URL") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError("must be an absolute http(s) URL")
    if parts.username is not None or parts.password is not None:
        raise ValueError("must not contain credentials (userinfo)")
    if parts.scheme == "http" and not http_ok(host):
        raise ValueError(f"must use https (http is allowed only for {allowed})")
    return value


class LedgerStoreSettings(BaseSettings):
    """What `ledger_export mtd` reads: it runs where there is no database and no Kong key."""

    # hide_input_in_errors keeps env values (secrets included) out of ValidationError text.
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    # S3 persist bucket (embedding cache, prefix embeddings/; spend ledger, prefix ledger/)
    persist_bucket: str | None = _env("PERSIST_BUCKET", default=None)
    s3_timeout_s: float = _env("S3_TIMEOUT_S", default=5.0, gt=0)
    s3_max_attempts: int = _env("S3_MAX_ATTEMPTS", default=2, ge=1, le=10)
    # `mtd` exits 3 when the month's ledger object holds this much or more (arch 09 9.5).
    preflight_ledger_max_usd: Decimal = _env(
        "PREFLIGHT_LEDGER_MAX_USD", default=Decimal("20"), gt=0
    )

    @field_validator("persist_bucket", mode="before")
    @classmethod
    def _unfilled_is_unset(cls, value: object) -> object:
        # Optional keys: a blank or placeholder line (as in .env.example) must not stop boot.
        if isinstance(value, str) and value.strip().lower() in PLACEHOLDER_SECRETS | {""}:
            return None
        return value


class Settings(LedgerStoreSettings):
    """The one typed config. No credential has a default; a missing required key fails boot."""

    env_profile: Literal["dev", "demo", "prod"] = _env("ENV_PROFILE", default="dev")

    # Database
    db_host: str = _env("DB_HOST")
    db_port: int = _env("DB_PORT", default=5432)
    db_name: str = _env("DB_NAME")
    db_user: str = _env("DB_USER")
    db_password: SecretStr = _env("DB_PASSWORD")
    # Passwords of the four database roles (arch 05 5.4). Only `jobs migrate` needs them, to create
    # the roles; a runtime process logs in with DB_USER and DB_PASSWORD.
    fa_owner_password: SecretStr | None = _env("FA_OWNER_PASSWORD", default=None)
    fa_app_password: SecretStr | None = _env("FA_APP_PASSWORD", default=None)
    fa_worker_password: SecretStr | None = _env("FA_WORKER_PASSWORD", default=None)
    fa_eval_password: SecretStr | None = _env("FA_EVAL_PASSWORD", default=None)
    db_pool_size: int = _env("DB_POOL_SIZE", gt=0)
    db_statement_timeout_ms: int = _env("DB_STATEMENT_TIMEOUT_MS", gt=0)
    db_connect_timeout_s: float = _env("DB_CONNECT_TIMEOUT_S", default=10.0, gt=0)

    # Hybrid retrieval (arch 05-1 5.12): the RRF constant, the HNSW search width, the statement
    # timeout of one attempt, the rows each leg returns and the fused candidates kept.
    rrf_k: int = _env("RRF_K", default=60, gt=0)
    hnsw_ef_search: int = _env("HNSW_EF_SEARCH", default=40, gt=0, le=1000)
    retrieval_timeout_ms: int = _env("RETRIEVAL_TIMEOUT_MS", default=400, gt=0)
    retrieval_leg_limit: int = _env("RETRIEVAL_LEG_LIMIT", default=30, gt=0)
    retrieval_candidate_limit: int = _env("RETRIEVAL_CANDIDATE_LIMIT", default=30, gt=0)

    # HTTP server (the `api` entrypoint); PORT is the Cloud Run convention
    port: int = _env("PORT", default=8000, gt=0, le=65535)

    # The cell this process runs in (ADR-049). It must be in src/cells/directory.json, and only
    # tenants homed here are served (others get 421).
    home_cell: str = _env("HOME_CELL", default=DEFAULT_HOME_CELL, pattern=rf"^{CELL_ID_PATTERN}$")

    # LLM (model ids are checked against LIFECYCLE_TABLE above by src/model_lifecycle.py)
    # Every model call goes through Kong (ADR-054); the app holds no provider key.
    kong_llm_base_url: str = _env("KONG_LLM_BASE_URL", default="http://localhost:8000/llm")
    kong_llm_api_key: SecretStr = _env("KONG_LLM_API_KEY")
    answer_model: str = _env("ANSWER_MODEL", default="gpt-6.1-terra")
    degrade_model: str = _env("DEGRADE_MODEL", default="gpt-6-luna")
    aux_model: str = _env("AUX_MODEL", default="gpt-6-luna")
    offline_model: str = _env("OFFLINE_MODEL", default="gpt-6.2-sol")
    llm_reasoning_effort: str = _env("LLM_REASONING_EFFORT", default="none")
    offline_reasoning_effort: str = _env("OFFLINE_REASONING_EFFORT", default="low")
    answer_max_completion_tokens: int = _env("ANSWER_MAX_COMPLETION_TOKENS", default=1200, gt=0)
    # A model retiring within this many days is reported (arch 06 section 6.6).
    model_retire_warn_days: int = _env("MODEL_RETIRE_WARN_DAYS", default=30, ge=0)

    # Retrieval confidence gate (arch 12 §12.11). RERANK_MODEL must be the model the committed
    # thresholds were fitted with; unset GATE_* keep the values of retrieval/gate_thresholds.json.
    # It must also equal AUX_MODEL: rerank goes through /llm/aux.
    rerank_model: str = _env("RERANK_MODEL", default="gpt-6-luna")
    # One try; the limit covers the whole call (arch 12.2 stage 7).
    rerank_timeout_ms: int = _env("RERANK_TIMEOUT_MS", default=1500, gt=0, le=60000)
    # The gate reads the top1-to-top6 score gap; with fewer passages it refuses reranked questions.
    rerank_top_n: int = _env("RERANK_TOP_N", default=6, ge=6, le=100)
    # Passages sent to the one rerank call, the first in RRF order (arch 12.2).
    rerank_candidates: int = _env("RERANK_CANDIDATES", default=15, ge=6)
    gate_score_min: float | None = _env("GATE_SCORE_MIN", default=None, ge=0, le=1)
    gate_gap_min: float | None = _env("GATE_GAP_MIN", default=None, ge=0, le=1)
    # Vector similarity an unscored result needs to be answered; unset: passages only.
    similarity_floor: float | None = _env("SIMILARITY_FLOOR", default=None, ge=-1, le=1)

    # Cognito (arch 08 8.2). Set pool id, client id and region together; without them protected
    # routes answer 503. The issuer is derived; the JWKS URL may be overridden.
    cognito_user_pool_id: str | None = _env(
        "COGNITO_USER_POOL_ID", default=None, pattern=r"^[A-Za-z0-9_-]+$"
    )
    cognito_app_client_id: str | None = _env("COGNITO_APP_CLIENT_ID", default=None)
    cognito_region: str | None = _env("COGNITO_REGION", default=None, pattern=r"^[a-z0-9-]+$")
    cognito_jwks_url: str | None = _env("COGNITO_JWKS_URL", default=None)
    # Seconds a fetched JWKS is used before a refresh, and how long it lives on if that fails.
    jwks_cache_ttl_s: float = _env("JWKS_CACHE_TTL_S", default=300.0, gt=0)
    jwks_stale_ttl_s: float = _env("JWKS_STALE_TTL_S", default=3600.0, gt=0)
    # Least seconds between two fetches caused by unknown kids or after a failure.
    jwks_refresh_cooldown_s: float = _env("JWKS_REFRESH_COOLDOWN_S", default=30.0, gt=0)
    jwks_timeout_s: float = _env("JWKS_TIMEOUT_S", default=5.0, gt=0)
    jwks_fetch_attempts: int = _env("JWKS_FETCH_ATTEMPTS", default=2, gt=0, le=5)
    jwks_retry_backoff_s: float = _env("JWKS_RETRY_BACKOFF_S", default=0.2, ge=0)
    # Entitlements read from `users` are reused this long (this bounds revocation); 0 turns it off.
    principal_cache_ttl_s: float = _env("PRINCIPAL_CACHE_TTL_S", default=60.0, ge=0)
    principal_cache_max_entries: int = _env("PRINCIPAL_CACHE_MAX_ENTRIES", default=1024, gt=0)

    # Embeddings through Kong /llm/embeddings (ADR-056); api and kong read the same EMBED_MODEL.
    embed_model: str = _env("EMBED_MODEL", default="text-embedding-3-small")
    embed_dim: int = _env("EMBED_DIM", default=1024, gt=0, le=1024)  # halfvec(1024)
    embed_batch_size: int = _env("EMBED_BATCH_SIZE", default=64, ge=1, le=1000)
    # Calls per request in total (429, 5xx, transport errors); backoff doubles, with jitter.
    embed_max_attempts: int = _env("EMBED_MAX_ATTEMPTS", default=3, ge=1, le=10)
    embed_backoff_ms: int = _env("EMBED_BACKOFF_MS", default=100, ge=0)
    # Both ASSUMPTIONS, not measured: the query limit covers the whole call with its
    # retries (arch 12.2 stage 5, p95); the document limit covers one batch with its retries.
    embed_query_timeout_ms: int = _env("EMBED_QUERY_TIMEOUT_MS", default=350, gt=0)
    embed_document_timeout_s: float = _env("EMBED_DOCUMENT_TIMEOUT_S", default=30.0, gt=0)

    # Langfuse: host and both keys are required only when enabled
    langfuse_enabled: bool = _env("LANGFUSE_ENABLED", default=False)
    langfuse_host: str | None = _env("LANGFUSE_HOST", default=None)
    langfuse_public_key: str | None = _env("LANGFUSE_PUBLIC_KEY", default=None)
    langfuse_secret_key: SecretStr | None = _env("LANGFUSE_SECRET_KEY", default=None)
    # Seconds one managed-prompt fetch may take (no retries); on a miss the local prompt is used.
    langfuse_prompt_timeout_s: int = _env("LANGFUSE_PROMPT_TIMEOUT_S", default=2, gt=0)

    # Seconds /readyz waits for its database check (SELECT 1) before reporting it failing.
    readiness_timeout_s: float = _env("READINESS_TIMEOUT_S", default=2.0, gt=0)
    # Seconds /readyz serves its last result (also a failing one) before probing again.
    readiness_cache_ttl_s: float = _env("READINESS_CACHE_TTL_S", default=5.0, gt=0)
    # Seconds a cached answer can be served (arch 12.6).
    answer_cache_ttl_s: int = _env("ANSWER_CACHE_TTL_S", default=86400, gt=0)
    # Seconds of silence before the event stream sends a ping (arch 06 6.2).
    sse_ping_s: float = _env("SSE_PING_S", default=15, gt=0)
    # Seconds one chat turn may take (arch 12.2).
    turn_deadline_s: float = _env("TURN_DEADLINE_S", default=60, gt=0)
    # Answer streams one process runs at once, and the wait for a free slot (arch 12.10).
    llm_max_inflight: int = _env("LLM_MAX_INFLIGHT", default=100, gt=0)
    llm_queue_wait_ms: int = _env("LLM_QUEUE_WAIT_MS", default=2000, gt=0)
    # Failures of one model within the window that open its breaker (arch 12.3).
    breaker_fails: int = _env("BREAKER_FAILS", default=5, gt=0)
    breaker_window_s: float = _env("BREAKER_WINDOW_S", default=30, gt=0)
    # POST /v1/chat requests one user and one tenant may send per minute (arch 06 6.1).
    rate_limit_user_per_min: int = _env("RATE_LIMIT_USER_PER_MIN", default=6, gt=0)
    rate_limit_tenant_per_min: int = _env("RATE_LIMIT_TENANT_PER_MIN", default=120, gt=0)
    # /v1/ requests one api task takes per minute before the token check (arch 08 8.3, ESTIMATE);
    # each worker process takes its share.
    rate_limit_fuse_chat_per_min: int = _env("RATE_LIMIT_FUSE_CHAT_PER_MIN", default=600, gt=0)
    rate_limit_fuse_resume_per_min: int = _env("RATE_LIMIT_FUSE_RESUME_PER_MIN", default=600, gt=0)
    rate_limit_fuse_other_per_min: int = _env("RATE_LIMIT_FUSE_OTHER_PER_MIN", default=1200, gt=0)
    # Largest /v1/ body in bytes and also the question cap: raising it raises that cap, and the
    # search's OR-word query fails (`stack depth limit exceeded`) from about 14,600 words.
    request_max_bytes: int = _env("REQUEST_MAX_BYTES", default=16384, gt=0)
    # uvicorn worker processes; the deploy sets the vCPU count.
    api_workers: int = _env("API_WORKERS", default=1, gt=0)
    # Valkey (arch 04 4.13). In prod the URL holds a user and password.
    valkey_url: SecretStr = _env("VALKEY_URL", default=SecretStr("redis://localhost:6379/0"))

    # PII
    pii_mode: str = _env("PII_MODE", default="regex")

    @field_validator(
        "cognito_user_pool_id",
        "cognito_app_client_id",
        "cognito_region",
        "cognito_jwks_url",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator(
        "db_host",
        "db_name",
        "db_user",
        "embed_model",
        "rerank_model",
        "answer_model",
        "degrade_model",
        "aux_model",
        "offline_model",
        "llm_reasoning_effort",
        "offline_reasoning_effort",
        mode="after",
    )
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value

    @field_validator(
        "db_password",
        "kong_llm_api_key",
        "fa_owner_password",
        "fa_app_password",
        "fa_worker_password",
        "fa_eval_password",
        mode="after",
    )
    @classmethod
    def _secret_not_blank(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        secret = value.get_secret_value().strip()
        if not secret:
            raise ValueError("must not be empty")
        if secret.lower() in PLACEHOLDER_SECRETS:
            raise ValueError("is still a placeholder; set a real value")
        return value

    @field_validator("kong_llm_api_key", mode="after")
    @classmethod
    def _header_safe(cls, value: SecretStr | None) -> SecretStr | None:
        # An HTTP client's header errors can quote the value, so refuse what would raise them.
        secret = value.get_secret_value().strip() if value else ""
        if not (secret.isascii() and secret.isprintable()):
            raise ValueError("must be printable ASCII")
        return value

    @field_validator("cognito_jwks_url", mode="after")
    @classmethod
    def _url_safe(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _http_url(value, LOCAL_HTTP_HOSTS.__contains__, "localhost")

    @field_validator("langfuse_host", mode="after")
    @classmethod
    def _langfuse_host_safe(cls, value: str | None, info: ValidationInfo) -> str | None:
        # A disabled install may hold the placeholder of .env.example.
        if not value or not info.data.get("langfuse_enabled"):
            return value
        return _http_url(value, LOCAL_HTTP_HOSTS.__contains__, "localhost")

    @field_validator("kong_llm_base_url", mode="after")
    @classmethod
    def _kong_url_safe(cls, value: str) -> str:
        return _http_url(
            value,
            lambda host: host in KONG_HTTP_HOSTS or INTERNAL_ALB_HOST.fullmatch(host) is not None,
            "localhost, kong and an internal ALB",
        )

    @field_validator("valkey_url", mode="after")
    @classmethod
    def _valkey_url_safe(cls, value: SecretStr) -> SecretStr:
        try:
            parts = urlsplit(value.get_secret_value())
            _ = parts.port  # its error quotes part of a password with an unencoded "/", "?" or "#"
            host = parts.hostname
        except ValueError:
            raise ValueError("is not a valid URL") from None
        if parts.scheme not in ("redis", "rediss") or not host:
            raise ValueError("must be a redis:// or rediss:// URL")
        return value

    @model_validator(mode="after")
    def _check_cross_field_rules(self) -> Settings:
        if self.langfuse_enabled:
            missing = [
                name
                for name, value in (
                    ("LANGFUSE_HOST", self.langfuse_host),
                    ("LANGFUSE_PUBLIC_KEY", self.langfuse_public_key),
                    ("LANGFUSE_SECRET_KEY", self.langfuse_secret_key),
                )
                if not value
            ]
            if missing:
                raise ValueError(f"LANGFUSE_ENABLED=true requires {', '.join(missing)}")
        cognito = {
            "COGNITO_USER_POOL_ID": self.cognito_user_pool_id,
            "COGNITO_APP_CLIENT_ID": self.cognito_app_client_id,
            "COGNITO_REGION": self.cognito_region,
        }
        unset = [name for name, value in cognito.items() if value is None]
        if unset and (len(unset) < len(cognito) or self.cognito_jwks_url):
            raise ValueError(f"the Cognito settings also need {', '.join(unset)}")
        if self.jwks_stale_ttl_s < self.jwks_cache_ttl_s:
            raise ValueError("JWKS_STALE_TTL_S must not be less than JWKS_CACHE_TTL_S")
        if self.rerank_model != self.aux_model:
            raise ValueError("RERANK_MODEL must equal AUX_MODEL: /llm/aux serves one model")
        return self

    @property
    def cognito_issuer(self) -> str:
        return (
            f"https://cognito-idp.{self.cognito_region}.amazonaws.com/{self.cognito_user_pool_id}"
        )

    @property
    def jwks_url(self) -> str:
        return self.cognito_jwks_url or f"{self.cognito_issuer}/.well-known/jwks.json"

    def database_dsn_for(self, database: str) -> str:
        """SQLAlchemy asyncpg DSN for `database` on the configured server. Contains the password."""
        user = quote(self.db_user, safe="")
        password = quote(self.db_password.get_secret_value(), safe="")
        return f"postgresql+asyncpg://{user}:{password}@{self.db_host}:{self.db_port}/{database}"

    @property
    def database_dsn(self) -> str:
        return self.database_dsn_for(self.db_name)
