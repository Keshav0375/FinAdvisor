"""Unit tests of the role helpers: no password may reach the server or a message."""

from __future__ import annotations

import base64
import importlib.util

import pytest
from pydantic import ValidationError

from src.config import Settings
from src.db.rls import ROLES, scram_verifier
from tests.conftest import BACKEND_DIR

PASSWORD = "unit-secret-marker-5512"  # gitleaks:allow


def _migration():  # type: ignore[no-untyped-def]
    path = BACKEND_DIR / "migrations" / "versions" / "0003_roles_rls.py"
    spec = importlib.util.spec_from_file_location("revision_0003", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_scram_verifier_is_salted_and_holds_no_password() -> None:
    verifier = scram_verifier(PASSWORD)
    assert verifier.startswith("SCRAM-SHA-256$4096:")
    assert PASSWORD not in verifier
    assert base64.b64encode(PASSWORD.encode()).decode() not in verifier
    assert verifier != scram_verifier(PASSWORD)
    assert scram_verifier(PASSWORD, b"0" * 16) == scram_verifier(PASSWORD, b"0" * 16)


@pytest.mark.parametrize("password", ["pässword", "line\nbreak"])
def test_scram_verifier_refuses_text_the_server_would_normalise(password: str) -> None:
    with pytest.raises(ValueError, match="printable ASCII") as raised:
        scram_verifier(password)
    assert password not in str(raised.value)


def test_role_statement_carries_the_verifier_not_the_password() -> None:
    statement = _migration()._role_statement("fa_app", PASSWORD)
    assert "PASSWORD 'SCRAM-SHA-256$" in statement
    assert PASSWORD not in statement
    for attribute in ("SUPERUSER", "CREATEDB", "CREATEROLE", "BYPASSRLS", "REPLICATION"):
        assert f"ALTER ROLE fa_app NO{attribute};" in statement


def test_migration_names_the_missing_password_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for role in ROLES[1:]:
        monkeypatch.delenv(f"{role.upper()}_PASSWORD")
    with pytest.raises(RuntimeError) as raised:
        _migration()._role_passwords()
    assert "FA_APP_PASSWORD, FA_WORKER_PASSWORD, FA_EVAL_PASSWORD" in str(raised.value)
    assert "FA_OWNER_PASSWORD" not in str(raised.value)


def test_settings_refuse_a_placeholder_role_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FA_APP_PASSWORD", "REPLACE_ME")
    with pytest.raises(ValidationError, match="FA_APP_PASSWORD"):
        Settings()  # type: ignore[call-arg]
