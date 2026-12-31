"""Database roles and row-level security (arch 05 5.4 and 05-1 5.11).

Migration 0003 creates the roles, grants and policies; 0004 adds the user lookup policy and 0005
the worker's read of the embedding generations; 0006 drops answer_cache; 0010 adds the tenant budget
tables and the ledger policies of fa_worker and fa_eval. This module holds what the runtime and the
tests share with them, and the check that the connected role cannot get around RLS.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

ROLES = ("fa_owner", "fa_app", "fa_worker", "fa_eval")

# Fixed ids of the two special tenants. They are literals in the policies, so no request setting
# can change them; the seed must create the tenants under these ids.
PUBLIC_TENANT_ID = uuid.UUID("00000000-0000-7000-8000-000000000001")
EVAL_TENANT_ID = uuid.UUID("00000000-0000-7000-8000-000000000002")

MIN_PGVECTOR = (0, 8)

_CONTENT = ("select_app", "worker", "eval_pin")
_SUBJECT = ("app", "eval", "eval_pin")
_SHARED = ("app", "eval", "eval_pin", "worker")
# Table -> suffixes of the policy names `<table>_<suffix>` that must exist.
_POLICY_SUFFIXES: dict[str, tuple[str, ...]] = {
    "tenants": ("select", "update_worker", "eval_pin"),
    "users": ("select_app", "lookup", "update_admin", "eval_pin"),
    "documents": _CONTENT,
    "document_versions": _CONTENT,
    "chunks": _CONTENT,
    "conversations": _SUBJECT,
    "messages": (*_SUBJECT, "worker"),
    "turn_events": _SUBJECT,
    "feedback": _SUBJECT,
    "outbox": _SHARED,
    "ingest_jobs": ("worker",),
    "quarantine_items": ("worker",),
    "erasure_ledger": ("worker",),
    "erasure_proof": ("worker",),
    "eval_scores": ("worker",),
    "embedding_generations": ("read", "worker", "select_worker"),
    "llm_ledger": ("read", "insert", "read_worker", "insert_worker", "insert_eval"),
    "tenant_budget": _SHARED,
    "budget_reservation": _SHARED,
    "langfuse_usage": ("app", "read"),
    "alembic_version": ("owner",),
}
EXPECTED_POLICIES = frozenset(
    f"{table}.{table}_{suffix}"
    for table, suffixes in _POLICY_SUFFIXES.items()
    for suffix in suffixes
)

_ATTRIBUTES = ("BYPASSRLS", "REPLICATION", "CREATEROLE", "CREATEDB")
# Any membership is refused: it can bring other policies, ownership or server access with it.
_ROLE_SQL = """SELECT rolsuper, rolbypassrls, rolreplication, rolcreaterole, rolcreatedb,
ARRAY(SELECT m.roleid::regrole::text FROM pg_auth_members m WHERE m.member = r.oid ORDER BY 1)
FROM pg_roles r WHERE rolname = current_user"""
_TABLES_SQL = """SELECT relname, pg_has_role(current_user, relowner, 'MEMBER'),
relrowsecurity AND relforcerowsecurity FROM pg_class
WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p') ORDER BY relname"""


class UnsafeRoleError(RuntimeError):
    """The connected role or the schema would not enforce tenant isolation."""


async def assert_role_safe(conn: AsyncConnection | AsyncSession) -> None:
    """Raise UnsafeRoleError, naming every problem, unless RLS binds the connected role."""
    problems: list[str] = []
    superuser, *attributes, member_of = (await conn.execute(text(_ROLE_SQL))).one()
    if superuser:
        problems.append("role is superuser")
    problems += [
        f"role has {name}" for name, has in zip(_ATTRIBUTES, attributes, strict=True) if has
    ]
    if member_of:
        problems.append(f"role is a member of: {', '.join(member_of)}")
    tables = (await conn.execute(text(_TABLES_SQL))).all()
    owned = [name for name, is_owner, _ in tables if is_owner]
    if owned:
        problems.append(f"role owns tables: {', '.join(owned)}")
    unforced = [name for name, _, forced in tables if not forced]
    if unforced:
        problems.append(f"RLS not forced on: {', '.join(unforced)}")
    version = (
        await conn.execute(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))
    ).scalar()
    if version is None or tuple(int(part) for part in version.split(".")[:2]) < MIN_PGVECTOR:
        problems.append("pgvector 0.8 or later is required")
    found = await conn.execute(
        text("SELECT tablename || '.' || policyname FROM pg_policies WHERE schemaname = 'public'")
    )
    missing = sorted(EXPECTED_POLICIES - set(found.scalars()))
    if missing:
        problems.append(f"missing policies: {', '.join(missing)}")
    if problems:
        raise UnsafeRoleError("; ".join(problems))


def scram_verifier(password: str, salt: bytes | None = None, iterations: int = 4096) -> str:
    """PostgreSQL SCRAM-SHA-256 verifier of `password`.

    CREATE/ALTER ROLE gets this instead of the password, so the server's statement log and error
    texts never hold the password. Printable ASCII only: the server would SASLprep other text.
    """
    if not (password.isascii() and password.isprintable()):
        raise ValueError("a database password must be printable ASCII")
    salt = os.urandom(16) if salt is None else salt
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    stored = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server = hmac.digest(salted, b"Server Key", "sha256")
    b64 = [base64.b64encode(part).decode() for part in (salt, stored, server)]
    return f"SCRAM-SHA-256${iterations}:{b64[0]}${b64[1]}:{b64[2]}"
