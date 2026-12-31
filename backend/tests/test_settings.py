from __future__ import annotations

import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.config import PLACEHOLDER_SECRETS, Settings

BACKEND_DIR = Path(__file__).resolve().parent.parent

REQUIRED_KEYS = [
    "DB_PASSWORD",
    "DB_HOST",
    "DB_NAME",
    "DB_USER",
    "DB_POOL_SIZE",
    "DB_STATEMENT_TIMEOUT_MS",
    "KONG_LLM_API_KEY",
]

SECRET_KEYS = ["DB_PASSWORD", "KONG_LLM_API_KEY"]

# Keys of .env.example that only the kong container reads; Settings never sees them.
KONG_ONLY_KEYS = {
    "OPENAI_API_KEY",
    "KONG_LLM_API_KEY_NEXT",
    "KONG_OFFLINE_ROUTE_ENABLED",
    "OPENAI_UPSTREAM_URL",
    "KONG_LLM_RATE_LIMIT_PER_MINUTE",
}


def build() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


class TestRequiredKeys:
    def test_valid_env_builds(self, settings_env: dict[str, str]) -> None:
        settings = build()
        assert settings.db_host == settings_env["DB_HOST"]
        assert settings.db_pool_size == 5
        assert settings.db_port == 5432
        assert settings.env_profile == "dev"
        assert settings.embed_model == "text-embedding-3-small"
        assert (settings.embed_max_attempts, settings.embed_backoff_ms) == (3, 100)

    @pytest.mark.parametrize("key", REQUIRED_KEYS)
    def test_missing_key_names_it(self, monkeypatch: pytest.MonkeyPatch, key: str) -> None:
        monkeypatch.delenv(key)
        with pytest.raises(ValidationError) as exc:
            build()
        assert key in str(exc.value)

    @pytest.mark.parametrize("key", SECRET_KEYS + ["DB_HOST", "DB_NAME", "DB_USER", "EMBED_MODEL"])
    def test_empty_value_rejected(self, monkeypatch: pytest.MonkeyPatch, key: str) -> None:
        monkeypatch.setenv(key, "  ")
        with pytest.raises(ValidationError) as exc:
            build()
        assert key in str(exc.value)

    @pytest.mark.parametrize("key", SECRET_KEYS)
    @pytest.mark.parametrize(
        "placeholder", ["REPLACE_ME", "changeme", "Change-Me", "PLACEHOLDER", "xxx", " XXX "]
    )
    def test_placeholder_secret_rejected(
        self, monkeypatch: pytest.MonkeyPatch, key: str, placeholder: str
    ) -> None:
        monkeypatch.setenv(key, placeholder)
        with pytest.raises(ValidationError) as exc:
            build()
        message = str(exc.value)
        assert key in message
        assert "placeholder" in message
        assert placeholder.strip() not in message

    def test_env_example_placeholder_rejected_for_every_secret(self) -> None:
        example = (BACKEND_DIR.parent / ".env.example").read_text(encoding="utf-8")
        values = dict(
            line.split("=", 1) for line in example.splitlines() if "=" in line and line[0] != "#"
        )
        for key in SECRET_KEYS:
            assert values[key].strip().lower() in PLACEHOLDER_SECRETS

    def test_short_other_secrets_still_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DB_PASSWORD", "x")
        assert build().db_password.get_secret_value() == "x"

    @pytest.mark.parametrize(
        "key",
        [
            "DB_POOL_SIZE",
            "DB_STATEMENT_TIMEOUT_MS",
            "ANSWER_MAX_COMPLETION_TOKENS",
            "SSE_PING_S",
            "TURN_DEADLINE_S",
        ],
    )
    def test_non_positive_int_rejected(self, monkeypatch: pytest.MonkeyPatch, key: str) -> None:
        monkeypatch.setenv(key, "0")
        with pytest.raises(ValidationError) as exc:
            build()
        assert key in str(exc.value)

    def test_bad_profile_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ENV_PROFILE", "staging")
        with pytest.raises(ValidationError) as exc:
            build()
        assert "ENV_PROFILE" in str(exc.value)


class TestLangfuse:
    def test_enabled_without_keys_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_ENABLED", "true")
        with pytest.raises(ValidationError) as exc:
            build()
        message = str(exc.value)
        for key in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
            assert key in message

    def test_disabled_without_keys_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_ENABLED", "false")
        assert build().langfuse_enabled is False

    def test_enabled_with_keys_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_ENABLED", "true")
        monkeypatch.setenv("LANGFUSE_HOST", "https://langfuse.test.invalid")
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "unit-lf-public")
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "unit-lf-secret")
        assert build().langfuse_enabled is True

    def test_prompt_timeout_default_and_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert build().langfuse_prompt_timeout_s == 2
        monkeypatch.setenv("LANGFUSE_PROMPT_TIMEOUT_S", "5")
        assert build().langfuse_prompt_timeout_s == 5
        monkeypatch.setenv("LANGFUSE_PROMPT_TIMEOUT_S", "0")
        with pytest.raises(ValidationError):
            build()


def test_langfuse_host_checked_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "unit-lf-public")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "unit-lf-secret")
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    for host in ("http://langfuse.example.com", "https://u:s3cret-pw@host", ""):
        monkeypatch.setenv("LANGFUSE_HOST", host)
        with pytest.raises(ValidationError) as exc:
            build()
        message = str(exc.value)
        assert "LANGFUSE_HOST" in message, host
        assert "s3cret-pw" not in message
        if host:
            assert host not in message

    monkeypatch.setenv("LANGFUSE_HOST", "http://localhost:3000")
    assert build().langfuse_enabled is True

    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    monkeypatch.setenv("LANGFUSE_HOST", "REPLACE_ME")
    assert build().langfuse_host == "REPLACE_ME"


class TestModels:
    def test_validation_error_does_not_echo_secrets(
        self, monkeypatch: pytest.MonkeyPatch, settings_env: dict[str, str]
    ) -> None:
        monkeypatch.setenv("LANGFUSE_ENABLED", "true")
        with pytest.raises(ValidationError) as exc:
            build()
        for key in SECRET_KEYS:
            assert settings_env[key] not in str(exc.value)


def _env_example() -> dict[str, str]:
    lines = (BACKEND_DIR.parent / ".env.example").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line and line[0] != "#")


def test_model_id_defaults() -> None:
    settings = build()
    defaults = {
        "ANSWER_MODEL": "gpt-6.1-terra",
        "DEGRADE_MODEL": "gpt-6-luna",
        "AUX_MODEL": "gpt-6-luna",
        "OFFLINE_MODEL": "gpt-6.2-sol",
    }
    assert {key: getattr(settings, key.lower()) for key in defaults} == defaults
    example = _env_example()
    assert {key: example[key] for key in defaults} == defaults
    assert settings.llm_reasoning_effort == "none"
    assert settings.offline_reasoning_effort == "low"
    assert settings.answer_max_completion_tokens == 1200


def test_rate_limit_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = build()
    assert (settings.rate_limit_user_per_min, settings.rate_limit_tenant_per_min) == (6, 120)
    example = _env_example()
    keys = ("RATE_LIMIT_USER_PER_MIN", "RATE_LIMIT_TENANT_PER_MIN")
    assert [example.get(key) for key in keys] == ["6", "120"]
    for key in keys:
        monkeypatch.setenv(key, "0")
        with pytest.raises(ValidationError, match=key):
            build()
        monkeypatch.delenv(key)


def test_edge_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = build()
    defaults = {
        "RATE_LIMIT_FUSE_CHAT_PER_MIN": 600,
        "RATE_LIMIT_FUSE_RESUME_PER_MIN": 600,
        "RATE_LIMIT_FUSE_OTHER_PER_MIN": 1200,
        "REQUEST_MAX_BYTES": 16384,
        "API_WORKERS": 1,
    }
    assert {key: getattr(settings, key.lower()) for key in defaults} == defaults
    example = _env_example()
    assert {key: example.get(key) for key in defaults} == {k: str(v) for k, v in defaults.items()}
    for key in defaults:
        monkeypatch.setenv(key, "0")
        with pytest.raises(ValidationError, match=key):
            build()
        monkeypatch.delenv(key)


def test_embed_dim_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_DIM", "1024")  # the column is halfvec(1024)
    assert build().embed_dim == 1024
    monkeypatch.setenv("EMBED_DIM", "1025")
    with pytest.raises(ValidationError, match="EMBED_DIM"):
        build()


def test_gateway_limit_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = build()
    defaults = {
        "LLM_MAX_INFLIGHT": 100,
        "LLM_QUEUE_WAIT_MS": 2000,
        "BREAKER_FAILS": 5,
        "BREAKER_WINDOW_S": 30,
    }
    assert {key: getattr(settings, key.lower()) for key in defaults} == defaults
    example = _env_example()
    assert {key: example.get(key) for key in defaults} == {k: str(v) for k, v in defaults.items()}
    for key in defaults:
        monkeypatch.setenv(key, "0")
        with pytest.raises(ValidationError, match=key):
            build()
        monkeypatch.delenv(key)


def test_env_example_kong_url() -> None:
    assert _env_example()["KONG_LLM_BASE_URL"] == "http://localhost:8100/llm"


@pytest.mark.parametrize(
    ("url", "boots"),
    [
        ("http://localhost:8100/llm", True),
        ("http://kong:8000/llm", True),
        ("http://internal-demo-123.us-east-1.elb.amazonaws.com/llm", True),
        ("https://example.com/llm", True),
        ("http://example.com/llm", False),
        ("http://demo-123.us-east-1.elb.amazonaws.com/llm", False),
        ("http://kong.example.com/llm", False),
        ("http://127.0.0.1:8100/llm", False),
        ("http://internal-x.elb.amazonaws.com.evil.com/llm", False),
        ("https://u:s3cret-pw@kong/llm", False),
    ],
)
def test_kong_url_http_hosts(monkeypatch: pytest.MonkeyPatch, url: str, boots: bool) -> None:
    monkeypatch.setenv("KONG_LLM_BASE_URL", url)
    if boots:
        assert build().kong_llm_base_url == url
        return
    with pytest.raises(ValidationError) as exc:
        build()
    message = str(exc.value)
    assert "KONG_LLM_BASE_URL" in message
    assert url not in message and "s3cret-pw" not in message


@pytest.mark.parametrize("value", ["key\nsecond-line", "kéy-value"])
def test_bad_kong_key_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("KONG_LLM_API_KEY", value)
    with pytest.raises(ValidationError) as exc:
        build()
    assert "KONG_LLM_API_KEY" in str(exc.value)
    assert "second-line" not in str(exc.value) and "kéy" not in str(exc.value)


class TestDsn:
    def test_dsn_shape(self, settings_env: dict[str, str]) -> None:
        dsn = build().database_dsn
        assert dsn == (
            "postgresql+asyncpg://unit_user:unit-db-pass@db.test.invalid:5432/finadvisor_unit"
        )

    def test_dsn_url_encodes_credentials(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DB_PASSWORD", "p@ss:w/rd#1")
        monkeypatch.setenv("DB_USER", "us er")
        dsn = build().database_dsn
        assert "p%40ss%3Aw%2Frd%231" in dsn
        assert "us+er" in dsn or "us%20er" in dsn
        assert dsn.count("@") == 1

    def test_dsn_for_other_database(self) -> None:
        assert build().database_dsn_for("other_db").endswith("/other_db")


class TestNoLeaks:
    def test_repr_and_str_hide_secrets(self, settings_env: dict[str, str]) -> None:
        settings = build()
        for text in (repr(settings), str(settings)):
            for key in SECRET_KEYS:
                assert settings_env[key] not in text

    def test_langfuse_secret_hidden(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "unit-lf-secret")
        assert "unit-lf-secret" not in repr(build())


class TestBootFailure:
    def test_missing_db_password_fails_boot(
        self, tmp_path: Path, settings_env: dict[str, str]
    ) -> None:
        absent = {"DB_PASSWORD"}
        env = {k: v for k, v in os.environ.items() if k not in absent}
        env.update({k: v for k, v in settings_env.items() if k not in absent})
        # cwd is an empty dir so no backend/.env can supply the key.
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "--app-dir",
                str(BACKEND_DIR),
                "--port",
                "0",
                "src.main:app",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode != 0
        assert "DB_PASSWORD" in result.stderr
        for key, value in settings_env.items():
            if key in SECRET_KEYS:
                assert value not in result.stderr


def test_env_example_keys_are_read() -> None:
    """Every .env.example key is read by config.py or is a compose host port (E0-T16 rule)."""
    example = (BACKEND_DIR.parent / ".env.example").read_text(encoding="utf-8")
    keys = [
        line.split("=", 1)[0] for line in example.splitlines() if "=" in line and line[0] != "#"
    ]
    read = {str(field.validation_alias) for field in Settings.model_fields.values()}
    unread = [key for key in keys if key not in read and key not in KONG_ONLY_KEYS]
    assert [key for key in unread if not key.endswith("_HOST_PORT")] == []
    assert set(keys) >= KONG_ONLY_KEYS
    assert {"EMBED_MODEL", "EMBED_DIM", "PERSIST_BUCKET"} <= set(keys)


@pytest.mark.parametrize("value", ["REPLACE_ME", " changeme ", "", "  "])
def test_unfilled_optional_keys_read_as_unset(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PERSIST_BUCKET", value)
    assert build().persist_bucket is None


def test_rerank_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = build()
    assert (
        settings.rerank_model,
        settings.rerank_timeout_ms,
        settings.rerank_candidates,
        settings.rerank_top_n,
    ) == ("gpt-6-luna", 1500, 15, 6)
    example = _env_example()
    keys = ("RERANK_MODEL", "RERANK_TIMEOUT_MS", "RERANK_CANDIDATES")
    assert [example[key] for key in keys] == ["gpt-6-luna", "1500", "15"]
    monkeypatch.setenv("RERANK_CANDIDATES", "5")
    with pytest.raises(ValidationError, match="RERANK_CANDIDATES"):
        build()


def test_chat_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = build()
    assert (settings.sse_ping_s, settings.turn_deadline_s, settings.similarity_floor) == (
        15,
        60,
        None,
    )
    example = _env_example()
    assert (example.get("SSE_PING_S"), example.get("TURN_DEADLINE_S")) == ("15", "60")
    assert "SIMILARITY_FLOOR" not in example
    monkeypatch.setenv("SIMILARITY_FLOOR", "0.4")
    assert build().similarity_floor == 0.4
    for bad in ("-1.5", "1.5", ""):
        monkeypatch.setenv("SIMILARITY_FLOOR", bad)
        with pytest.raises(ValidationError, match="SIMILARITY_FLOOR"):
            build()


def test_rerank_model_must_equal_aux_model(monkeypatch: pytest.MonkeyPatch) -> None:
    for only in ("RERANK_MODEL", "AUX_MODEL"):
        with monkeypatch.context() as env:
            env.setenv(only, "other-model")
            with pytest.raises(ValidationError) as exc:
                build()
        assert "RERANK_MODEL" in str(exc.value) and "AUX_MODEL" in str(exc.value), only
    monkeypatch.setenv("RERANK_MODEL", "other-model")
    monkeypatch.setenv("AUX_MODEL", "other-model")
    assert build().rerank_model == "other-model"


def test_valkey_url(monkeypatch: pytest.MonkeyPatch) -> None:
    assert build().valkey_url.get_secret_value() == "redis://localhost:6379/0"
    monkeypatch.setenv("VALKEY_URL", "rediss://u:p@h:6379/0")
    assert build().valkey_url.get_secret_value() == "rediss://u:p@h:6379/0"
    monkeypatch.setenv("VALKEY_URL", "redis://u:s3cret-pw@h:6379/0")
    assert "s3cret-pw" not in repr(build())
    for bad in (
        "http://x",
        "http://u:s3cret-pw@x",
        "redis://u:s3cret-pw/x@h:6379/0",
        "",
    ):
        monkeypatch.setenv("VALKEY_URL", bad)
        with pytest.raises(ValidationError) as exc:
            build()
        assert "VALKEY_URL" in str(exc.value), bad
        assert "s3cret-pw" not in str(exc.value), bad


class TestEngine:
    def test_engine_uses_pool_size_and_statement_timeout(self) -> None:
        from src.db.session import build_engine

        factory = build_engine(build())
        engine = factory.kw["bind"]
        assert engine.pool.size() == 5  # type: ignore[attr-defined]
        assert engine.url.host == "db.test.invalid"
        assert "unit-db-pass" not in repr(engine.url)


def test_cognito_keys_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every key of .env.example is read by config.py or is a compose host port (E0-T16 check)."""
    lines = (BACKEND_DIR.parent / ".env.example").read_text(encoding="utf-8").splitlines()
    example = dict(line.split("=", 1) for line in lines if "=" in line and line[0] != "#")
    read = {field.validation_alias for field in Settings.model_fields.values()}
    ports = {"POSTGRES_HOST_PORT", "KAFKA_HOST_PORT", "API_HOST_PORT", "VALKEY_HOST_PORT"}
    ports.add("KONG_LLM_HOST_PORT")
    assert set(example) - read - ports - KONG_ONLY_KEYS == set()
    assert "JWT_SECRET" not in example and "JWT_SECRET" not in read

    for name, value in example.items():
        monkeypatch.setenv(name, "filled-in" if value == "REPLACE_ME" else value)
    settings = build()
    assert settings.cognito_user_pool_id == example["COGNITO_USER_POOL_ID"]
    assert settings.cognito_app_client_id == example["COGNITO_APP_CLIENT_ID"]
    assert settings.cognito_region == example["COGNITO_REGION"]
    assert example["COGNITO_JWKS_URL"] == "" and settings.cognito_jwks_url is None
    assert settings.jwks_url.endswith(f"/{settings.cognito_user_pool_id}/.well-known/jwks.json")


def test_preflight_ledger_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.config import LedgerStoreSettings  # here, so the other tests still collect

    assert build().preflight_ledger_max_usd == Decimal("20")
    monkeypatch.setenv("PREFLIGHT_LEDGER_MAX_USD", "0")
    with pytest.raises(ValidationError) as exc:
        build()
    assert "PREFLIGHT_LEDGER_MAX_USD" in str(exc.value)

    # `mtd` runs on a runner with no database and no Kong key.
    monkeypatch.delenv("PREFLIGHT_LEDGER_MAX_USD")
    for key in ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD", "DB_POOL_SIZE", "KONG_LLM_API_KEY"):
        monkeypatch.delenv(key)
    store = LedgerStoreSettings(_env_file=None)  # type: ignore[call-arg]
    assert store.preflight_ledger_max_usd == Decimal("20")
