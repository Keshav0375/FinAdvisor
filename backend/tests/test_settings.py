from __future__ import annotations

import os
import subprocess
import sys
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
        "key", ["DB_POOL_SIZE", "DB_STATEMENT_TIMEOUT_MS", "ANSWER_MAX_COMPLETION_TOKENS"]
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


class TestVoyageBaseUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "https://api.voyageai.com",
            "https://egress.example.com/proxy",
            "http://localhost",
            "http://localhost:8080",
            "http://127.0.0.1:9000",
            "http://[::1]:9000",
        ],
    )
    def test_accepted(self, monkeypatch: pytest.MonkeyPatch, url: str) -> None:
        monkeypatch.setenv("VOYAGE_BASE_URL", url)
        assert build().voyage_base_url == url

    @pytest.mark.parametrize(
        "url",
        [
            "http://example.com",
            "http://api.voyageai.com",
            "http://localhost.evil.com",
            "ftp://localhost",
            "api.voyageai.com",
            "https://",
            "https://user:s3cret-pw@api.voyageai.com",
            "https://user@api.voyageai.com",
            "http://user:s3cret-pw@localhost",
        ],
    )
    def test_rejected_names_var_and_hides_value(
        self, monkeypatch: pytest.MonkeyPatch, url: str
    ) -> None:
        monkeypatch.setenv("VOYAGE_BASE_URL", url)
        with pytest.raises(ValidationError) as exc:
            build()
        assert "VOYAGE_BASE_URL" in str(exc.value)
        assert "s3cret-pw" not in str(exc.value)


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


def test_voyage_key_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every .env.example key is read by config.py or is a compose host port (E0-T16 rule)."""
    example = (BACKEND_DIR.parent / ".env.example").read_text(encoding="utf-8")
    keys = [
        line.split("=", 1)[0] for line in example.splitlines() if "=" in line and line[0] != "#"
    ]
    read = {str(field.validation_alias) for field in Settings.model_fields.values()}
    unread = [key for key in keys if key not in read and key not in KONG_ONLY_KEYS]
    assert [key for key in unread if not key.endswith("_HOST_PORT")] == []
    assert set(keys) >= KONG_ONLY_KEYS
    assert {"VOYAGE_API_KEY", "EMBED_MODEL", "EMBED_DIM", "PERSIST_BUCKET"} <= set(keys)

    assert build().voyage_api_key is None  # optional: boot needs no Voyage key
    monkeypatch.setenv("VOYAGE_API_KEY", "unit-voyage-key")
    settings = build()
    assert settings.voyage_api_key is not None
    assert settings.voyage_api_key.get_secret_value() == "unit-voyage-key"
    assert "unit-voyage-key" not in repr(settings)


@pytest.mark.parametrize("value", ["REPLACE_ME", " changeme ", "", "  "])
def test_unfilled_optional_keys_read_as_unset(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("VOYAGE_API_KEY", value)
    monkeypatch.setenv("PERSIST_BUCKET", value)
    settings = build()
    assert settings.voyage_api_key is None and settings.persist_bucket is None


@pytest.mark.parametrize("value", ["key\nsecond-line", "kéy-value"])
def test_bad_voyage_key_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("VOYAGE_API_KEY", value)
    with pytest.raises(ValidationError) as exc:
        build()
    assert "VOYAGE_API_KEY" in str(exc.value)
    assert "second-line" not in str(exc.value) and "kéy" not in str(exc.value)


def test_voyage_base_url_must_be_https(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOYAGE_BASE_URL", "http://voyage.example.com/v1")
    with pytest.raises(ValidationError) as exc:
        build()
    assert "VOYAGE_BASE_URL" in str(exc.value)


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
