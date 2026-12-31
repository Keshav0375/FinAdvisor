from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError, ProgrammingError

from src import entrypoint
from src.config import Settings
from src.db.migration_guard import REFUSE_UNVERSIONED_ATTR, check_versioned

BACKEND_DIR = Path(__file__).resolve().parent.parent
MIGRATE_TIMEOUT_S = 30


def test_bogus_command_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        entrypoint.main(["bogus"])
    assert raised.value.code == 2
    assert "usage:" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [[], ["jobs"], ["jobs", "bogus"], ["api", "extra"]])
def test_incomplete_or_unknown_commands_exit_2(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        entrypoint.main(argv)
    assert raised.value.code == 2


def test_api_serves_on_all_interfaces_with_one_process(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: calls.append((a, kw)))
    assert entrypoint.main(["api"]) == 0
    assert calls == [
        (
            ("src.main:app",),
            {"host": "0.0.0.0", "port": 8000, "workers": 1, "timeout_keep_alive": 305},
        )
    ]


def test_api_keep_alive_and_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_WORKERS", "3")
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: calls.append(kw))
    assert entrypoint.main(["api"]) == 0
    assert (calls[0]["workers"], calls[0]["timeout_keep_alive"]) == (3, 305)


def test_api_port_comes_from_port_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PORT", "8123")
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: calls.append(kw))
    assert entrypoint.main(["api"]) == 0
    assert calls[0]["port"] == 8123


def test_invalid_config_exits_nonzero_without_running(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DB_HOST")
    ran: list[str] = []
    monkeypatch.setattr(command, "upgrade", lambda *a, **kw: ran.append("upgrade"))
    assert entrypoint.main(["jobs", "migrate"]) == 1
    assert ran == []
    assert "DB_HOST" in capsys.readouterr().out


def test_migrate_upgrades_to_head_with_the_repo_alembic_ini(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    def fake_upgrade(config: Config, revision: str) -> None:
        calls.append((config.config_file_name or "", revision))

    monkeypatch.setattr(command, "upgrade", fake_upgrade)
    assert entrypoint.main(["jobs", "migrate"]) == 0
    assert calls == [(str(BACKEND_DIR / "alembic.ini"), "head")]


def test_invalid_config_logs_field_names_and_types_but_never_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rejected = "replace_me"
    monkeypatch.setenv("KONG_LLM_API_KEY", rejected)
    monkeypatch.setenv("DB_PORT", "not-a-port-7c1e")
    assert entrypoint.main(["jobs", "migrate"]) == 1
    out = capsys.readouterr().out
    assert "config_invalid" in out
    assert '"field": "KONG_LLM_API_KEY"' in out and '"field": "DB_PORT"' in out
    assert '"type": "value_error"' in out and '"type": "int_parsing"' in out
    assert rejected not in out
    assert "not-a-port-7c1e" not in out


def test_config_errors_names_model_level_errors_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    try:
        Settings()
    except ValidationError as exc:
        assert entrypoint.config_errors(exc) == [{"field": "settings", "type": "value_error"}]
    else:
        pytest.fail("Settings accepted Langfuse enabled without its keys")


def test_migrate_turns_on_the_unversioned_schema_check(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []
    monkeypatch.setattr(
        command,
        "upgrade",
        lambda config, revision: seen.append(config.attributes.get(REFUSE_UNVERSIONED_ATTR)),
    )
    assert entrypoint.main(["jobs", "migrate"]) == 0
    assert seen == [True]


def test_migrate_refuses_a_schema_sql_database_with_one_clear_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refusing_upgrade(config: Config, revision: str) -> None:
        check_versioned(["documents", "chunks", "suitability_rules"])

    monkeypatch.setattr(command, "upgrade", refusing_upgrade)
    assert entrypoint.main(["jobs", "migrate"]) == 1
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    assert "migrate_refused" in lines[0]
    assert "python -m alembic stamp 0001" in lines[0]
    assert "migrate_failed" not in lines[0]


def test_migrate_failure_is_nonzero_and_hides_the_password(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    password = Settings().db_password.get_secret_value()

    def failing_upgrade(config: Config, revision: str) -> None:
        raise OperationalError("connect", {}, Exception(f"postgresql://u:{password}@h/db refused"))

    monkeypatch.setattr(command, "upgrade", failing_upgrade)
    assert entrypoint.main(["jobs", "migrate"]) == 1
    out = capsys.readouterr().out
    assert "migrate_failed" in out
    assert password not in out


def test_migrate_failure_never_logs_the_statement_or_the_driver_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parts = ("c2FsdHNhbHQ=", "c3RvcmVka2V5", "c2VydmVya2V5")
    verifier = f"SCRAM-SHA-256$4096:{parts[0]}${parts[1]}:{parts[2]}"

    class DriverError(Exception):
        sqlstate = "42601"

    def failing_upgrade(config: Config, revision: str) -> None:
        statement = f"ALTER ROLE fa_app LOGIN PASSWORD '{verifier}'"
        raise ProgrammingError(statement, {}, DriverError(f"syntax error near '{verifier}'"))

    monkeypatch.setattr(command, "upgrade", failing_upgrade)
    assert entrypoint.main(["jobs", "migrate"]) == 1
    captured = capsys.readouterr()
    for part in ("SCRAM", "syntax error", *parts):
        assert part not in captured.out + captured.err
    logged = json.loads(captured.out)
    assert (logged["error_type"], logged["sqlstate"]) == ("ProgrammingError", "42601")
    assert (logged["revision"], logged["line"]) == (None, None)
    settings = Settings()
    assert (logged["host"], logged["port"], logged["database"]) == (
        settings.db_host,
        settings.db_port,
        settings.db_name,
    )


_FAKE_REVISION = """revision, down_revision = "0009", "0008"
def _run(error):
    raise error
def upgrade(error):
    _run(error)
"""


@pytest.mark.parametrize(
    ("error", "sqlstate", "line"),
    [
        # Our own error: the line that raised it.
        (RuntimeError("needs a password"), None, 3),
        # A database error: the line of upgrade() that names the step, not the shared helper.
        (asyncpg.DuplicateTableError("exists"), "42P07", 5),
    ],
)
def test_migrate_failure_logs_the_revision_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    sqlstate: str | None,
    line: int,
) -> None:
    revision_file: dict[str, Any] = {}
    exec(compile(_FAKE_REVISION, "0009_fake.py", "exec"), revision_file)
    monkeypatch.setattr(command, "upgrade", lambda *a: revision_file["upgrade"](error))
    assert entrypoint.main(["jobs", "migrate"]) == 1
    logged = json.loads(capsys.readouterr().out)
    assert (logged["sqlstate"], logged["revision"], logged["line"]) == (sqlstate, "0009", line)


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_migrate_against_closed_port_fails_fast_without_leaking_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    password = "sentinel-db-password-9f3a"
    monkeypatch.setenv("DB_HOST", "127.0.0.1")
    monkeypatch.setenv("DB_PORT", str(_closed_port()))
    monkeypatch.setenv("DB_PASSWORD", password)
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-m", "src.entrypoint", "jobs", "migrate"],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        timeout=MIGRATE_TIMEOUT_S,
    )
    elapsed = time.monotonic() - started
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert elapsed < MIGRATE_TIMEOUT_S
    assert "migrate_failed" in output
    assert password not in output
