"""`llm_ledger` on a migrated PostgreSQL: the append as `fa_app` and the month backfill (E2-T7)."""

from __future__ import annotations

import sys
import uuid
from collections.abc import Callable
from datetime import date
from decimal import Decimal

import pytest
from pydantic import SecretStr
from sqlalchemy import text

from src.config import Settings
from src.db.rls import ROLES
from src.db.session import build_engine
from tests.integration.rls_support import password
from tests.test_migrations import (
    _admin_url,
    _alembic,
    _execute,
    _run,
    _run_async,
    _scalars_sync,
    _settings_env,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available")]


async def test_append_new_columns(database: str) -> None:
    from src.llm_gateway.meter import Ledger  # here, so the backfill test still collects

    url = _admin_url()
    settings = Settings(_env_file=None).model_copy(  # type: ignore[call-arg]
        update={
            "db_host": url.host,
            "db_port": url.port,
            "db_name": database,
            "db_user": "fa_app",
            "db_password": SecretStr(password("fa_app")),
        }
    )
    sessions = build_engine(settings)
    tenant, turn = uuid.uuid4(), uuid.uuid4()
    try:
        ledger = Ledger(sessions)
        await ledger.append(
            provider="openai",
            model="gpt-6.1-terra",
            tokens_in=6100,
            tokens_out=800,
            cost_usd=Decimal("0.00839"),
            request_id="req-full",
            tenant_id=tenant,
            turn_id=turn,
            month=date(2026, 1, 1),
            estimated=True,
        )
        await ledger.append(
            provider="openai",
            model="text-embedding-3-small",
            tokens_in=1,
            tokens_out=0,
            cost_usd=Decimal("0.00000002"),
            request_id="req-bare",
        )
        async with sessions() as session:
            query = text("SELECT * FROM llm_ledger ORDER BY request_id DESC")
            full, bare = (await session.execute(query)).mappings().all()
    finally:
        await sessions.kw["bind"].dispose()

    assert full["request_id"] == "req-full"
    assert (full["provider"], full["model"]) == ("openai", "gpt-6.1-terra")
    assert (full["tokens_in"], full["tokens_out"]) == (6100, 800)
    assert full["cost_usd"] == Decimal("0.00839")
    assert (full["tenant_id"], full["turn_id"]) == (tenant, turn)
    assert full["month"] == date(2026, 1, 1)
    assert full["estimated"] is True

    assert bare["cost_usd"] == Decimal("0.00000002")
    assert (bare["tenant_id"], bare["turn_id"]) == (None, None)
    assert bare["month"] == bare["ts"].date().replace(day=1)  # asyncpg returns ts in UTC
    assert bare["estimated"] is False
    assert full["id"] != bare["id"]


def test_backfill_as_owner(new_database: Callable[[], str]) -> None:
    """A non-superuser migrate must fill `month`, though FORCE RLS gives it no update policy."""
    database = new_database()
    # A session not in UTC, so the backfill must convert: 01:30 UTC on 1 December is November here.
    zone = f"ALTER DATABASE \"{database}\" SET timezone = 'America/New_York'"
    _run_async(_execute(database, zone))
    _alembic(database, "upgrade", "0006")
    _run_async(
        _execute(
            database,
            "INSERT INTO llm_ledger (id, ts, provider, model, tokens_in, tokens_out, cost_usd) "
            f"VALUES ('{uuid.uuid4()}', '2026-11-30 23:30:00-02', 'p', 'm', 1, 1, 0.5)",
        )
    )
    env = _settings_env(database)
    env.update(DB_USER="fa_owner", DB_PASSWORD=password("fa_owner"))
    for name in [f"{role.upper()}_PASSWORD" for role in ROLES]:
        del env[name]

    upgraded = _run([sys.executable, "-m", "alembic", "upgrade", "head"], env)

    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    # 23:30 at -02:00 on 30 November is 1 December in UTC.
    assert _scalars_sync(database, "SELECT month FROM llm_ledger") == [date(2026, 12, 1)]
    forced = "SELECT relforcerowsecurity FROM pg_class WHERE oid = 'llm_ledger'::regclass"
    assert _scalars_sync(database, forced) == [True]
