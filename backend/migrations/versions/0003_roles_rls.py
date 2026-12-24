"""Four database roles, their grants, FORCE RLS and policies (arch 05 5.4, 05-1 5.11).

Revision ID: 0003
Revises: 0002

Runs as a superuser, or as the database owner with CREATEROLE (the RDS admin; ADMIN OPTION on
any of the four roles that already exists, and the vector extension installed). That admin stays
a member of fa_owner. Afterwards fa_owner owns every table and can run `jobs migrate` itself.
A later data migration runs under FORCE RLS as fa_owner, so it needs its own policy. Roles
belong to the cluster: they are created guarded and never dropped.
"""

from __future__ import annotations

from alembic import op

from src.config import Settings
from src.db.rls import EVAL_TENANT_ID, PUBLIC_TENANT_ID, ROLES, scram_verifier

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

_TENANT = "current_setting('app.tenant_id')::uuid"
_USER = "current_setting('app.user_id')::uuid"
_ROLE = "current_setting('app.role')"
_PUBLIC = f"'{PUBLIC_TENANT_ID}'::uuid"
_EVAL = f"'{EVAL_TENANT_ID}'::uuid"

_OWN = f"tenant_id = {_TENANT}"
# The setting is compared first, so an unset one raises before the public literal can match.
_OWN_OR_PUBLIC = f"(tenant_id = {_TENANT} OR tenant_id = {_PUBLIC})"
_OWN_NOT_PUBLIC = f"{_OWN} AND tenant_id <> {_PUBLIC}"
_ACL = (
    "tier_required <= current_setting('app.tier')::int "
    "AND jurisdiction = ANY (string_to_array(current_setting('app.jurisdictions'), ','))"
)
_OWN_SUBJECT = f"{_OWN} AND user_id = {_USER}"
_OWN_MESSAGE = (
    f"{_OWN} AND EXISTS (SELECT 1 FROM conversations c WHERE c.tenant_id = messages.tenant_id "
    f"AND c.id = messages.conversation_id AND c.user_id = {_USER})"
)
# feedback must also point at a message the user can see (FK checks bypass RLS).
_SEEN_MESSAGE = (
    "EXISTS (SELECT 1 FROM messages m WHERE m.tenant_id = feedback.tenant_id "
    "AND m.id = feedback.message_id)"
)

# Tables whose RLS this revision switches on (v2_chunks already has it since 0001).
_RLS_TABLES = (
    "tenants",
    "embedding_generations",
    "users",
    "documents",
    "document_versions",
    "chunks",
    "conversations",
    "messages",
    "turn_events",
    "answer_cache",
    "ingest_jobs",
    "outbox",
    "quarantine_items",
    "erasure_ledger",
    "erasure_proof",
    "eval_scores",
    "feedback",
    "llm_ledger",
    "langfuse_usage",
    "v2_documents",
    "suitability_rules",
    "alembic_version",
)

_GRANTS = (
    "GRANT SELECT ON chunks, documents, document_versions, tenants, users, "
    "embedding_generations TO fa_app, fa_eval",
    "GRANT SELECT, INSERT, UPDATE ON conversations, messages, turn_events, feedback, "
    "answer_cache, outbox, langfuse_usage TO fa_app",
    "GRANT SELECT, INSERT ON llm_ledger TO fa_app",
    "GRANT SELECT ON conversations, messages, turn_events, feedback, answer_cache, outbox, "
    "langfuse_usage, llm_ledger TO fa_eval",
    "GRANT SELECT, INSERT, UPDATE, DELETE ON chunks, documents, document_versions TO fa_worker",
    "GRANT SELECT, UPDATE ON ingest_jobs, quarantine_items, outbox TO fa_worker",
    "GRANT INSERT ON erasure_ledger, erasure_proof, eval_scores TO fa_worker",
    "GRANT DELETE ON answer_cache TO fa_worker",
    "GRANT SELECT (tenant_id, cache_key, source_document_ids, expires_at) ON answer_cache "
    "TO fa_worker",
    "GRANT SELECT ON messages TO fa_worker",
    "GRANT SELECT (id, corpus_epoch, active_embed_gen), UPDATE (corpus_epoch, active_embed_gen) "
    "ON tenants TO fa_worker",
    "GRANT UPDATE (status) ON embedding_generations TO fa_worker",
)


# A non-superuser admin may not even name these in ALTER ROLE unless it holds them itself, so
# each is cleared only on an existing role that really has it (and then fails loudly if refused).
_PRIVILEGED = (
    ("rolsuper", "NOSUPERUSER"),
    ("rolcreatedb", "NOCREATEDB"),
    ("rolcreaterole", "NOCREATEROLE"),
    ("rolbypassrls", "NOBYPASSRLS"),
    ("rolreplication", "NOREPLICATION"),
)
# The non-superuser admin needs fa_owner's privileges to hand the tables over, and keeps them:
# alembic writes its version after upgrade(), under the fa_owner-only policy.
_JOIN_OWNER = """DO $member$
BEGIN
  IF NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
    GRANT fa_owner TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;
  END IF;
END
$member$"""
# A temporary table shadows a real one for the rest of a pooled session.
_TEMPORARY = """DO $temp$
BEGIN
  EXECUTE format('{change} PUBLIC', current_database());
END
$temp$"""
# The REVOKE of a role that does not own the database only warns, so its result is checked.
_TEMPORARY_GONE = f"""DO $check$
BEGIN
  IF EXISTS (SELECT FROM unnest(ARRAY{list(ROLES[1:])}) AS app(name)
             WHERE has_database_privilege(app.name, current_database(), 'TEMPORARY')) THEN
    RAISE EXCEPTION 'fa_app, fa_worker or fa_eval can still create temporary tables: the '
      'database owner or a superuser must run the revoke or this migration';
  END IF;
END
$check$"""


def _policy(
    table: str,
    suffix: str,
    command: str,
    roles: str,
    using: str | None = None,
    check: str | None = None,
    kind: str = "PERMISSIVE",
) -> tuple[str, str]:
    sql = f"CREATE POLICY {table}_{suffix} ON {table} AS {kind} FOR {command} TO {roles}"
    if using:
        sql += f" USING ({using})"
    if check:
        sql += f" WITH CHECK ({check})"
    return table, sql


def _eval_pin(table: str, column: str = "tenant_id") -> tuple[str, str]:
    """fa_eval sees the eval and public tenants only, whatever app.tenant_id says."""
    using = f"{column} IN ({_EVAL}, {_PUBLIC})"
    return _policy(table, "eval_pin", "SELECT", "fa_eval", using, kind="RESTRICTIVE")


def _policies() -> list[tuple[str, str]]:
    """(table, CREATE POLICY statement) for every policy of this revision."""
    acl_read = f"{_OWN_OR_PUBLIC} AND {_ACL}"
    version_read = (
        f"{_OWN_OR_PUBLIC} AND EXISTS (SELECT 1 FROM documents d WHERE "
        "d.tenant_id = document_versions.tenant_id AND d.id = document_versions.doc_id)"
    )
    policies = [
        _policy(
            "tenants",
            "select",
            "SELECT",
            "fa_app, fa_eval, fa_worker",
            f"id = {_TENANT} OR id = {_PUBLIC}",
        ),
        _policy(
            "tenants",
            "update_worker",
            "UPDATE",
            "fa_worker",
            f"id = {_TENANT}",
            f"id = {_TENANT}",
        ),
        _eval_pin("tenants", "id"),
        _policy(
            "users",
            "select_app",
            "SELECT",
            "fa_app, fa_eval",
            f"{_OWN} AND ({_ROLE} = 'admin' OR id = {_USER})",
        ),
        _policy(
            "users",
            "update_admin",
            "UPDATE",
            "fa_app",
            f"{_OWN_NOT_PUBLIC} AND {_ROLE} = 'admin'",
            f"{_OWN_NOT_PUBLIC} AND {_ROLE} = 'admin'",
        ),
        _eval_pin("users"),
    ]
    for table, read in (
        ("documents", acl_read),
        ("document_versions", version_read),
        ("chunks", acl_read),
    ):
        policies += [
            _policy(table, "select_app", "SELECT", "fa_app, fa_eval", read),
            _policy(table, "worker", "ALL", "fa_worker", _OWN, _OWN),
            _eval_pin(table),
        ]
    for table, own, check in (
        ("conversations", _OWN_SUBJECT, f"{_OWN_SUBJECT} AND tenant_id <> {_PUBLIC}"),
        ("messages", _OWN_MESSAGE, f"{_OWN_MESSAGE} AND tenant_id <> {_PUBLIC}"),
        ("turn_events", _OWN_SUBJECT, f"{_OWN_SUBJECT} AND tenant_id <> {_PUBLIC}"),
        (
            "feedback",
            _OWN_SUBJECT,
            f"{_OWN_SUBJECT} AND tenant_id <> {_PUBLIC} AND {_SEEN_MESSAGE}",
        ),
        ("answer_cache", _OWN, _OWN_NOT_PUBLIC),
        ("outbox", _OWN, _OWN_NOT_PUBLIC),
    ):
        policies += [
            _policy(table, "app", "ALL", "fa_app", own, check),
            _policy(table, "eval", "SELECT", "fa_eval", own),
            _eval_pin(table),
        ]
    policies.append(_policy("messages", "worker", "SELECT", "fa_worker", _OWN))
    for table in (
        "answer_cache",
        "outbox",
        "ingest_jobs",
        "quarantine_items",
        "erasure_ledger",
        "erasure_proof",
        "eval_scores",
    ):
        policies.append(_policy(table, "worker", "ALL", "fa_worker", _OWN, _OWN))
    policies += [
        # Global tables: no tenant column, so only the roles with a grant get a policy.
        _policy("embedding_generations", "read", "SELECT", "fa_app, fa_eval", "true"),
        _policy("embedding_generations", "worker", "UPDATE", "fa_worker", "true", "true"),
        _policy("llm_ledger", "read", "SELECT", "fa_app, fa_eval", "true"),
        _policy("llm_ledger", "insert", "INSERT", "fa_app", check="true"),
        _policy("langfuse_usage", "app", "ALL", "fa_app", "true", "true"),
        _policy("langfuse_usage", "read", "SELECT", "fa_eval", "true"),
        # alembic reads and writes its version as the owner, which FORCE binds too.
        _policy("alembic_version", "owner", "ALL", "fa_owner", "true", "true"),
    ]
    return policies


def _role_passwords() -> dict[str, str]:
    settings = Settings()  # type: ignore[call-arg]
    passwords, missing = {}, []
    for role in ROLES:
        secret = getattr(settings, f"{role}_password")
        if secret is None:
            missing.append(f"{role.upper()}_PASSWORD")
        else:
            passwords[role] = secret.get_secret_value()
    if missing:
        raise RuntimeError(f"revision 0003 needs {', '.join(missing)}")
    return passwords


def _role_statement(role: str, password: str) -> str:
    clear = "\n".join(
        f"      IF (SELECT {column} FROM pg_roles WHERE rolname = '{role}') THEN\n"
        f"        ALTER ROLE {role} {attribute};\n"
        "      END IF;"
        for column, attribute in _PRIVILEGED
    )
    # Other databases of the cluster may create the same role at the same moment: retry then.
    return f"""DO $role$
BEGIN
  FOR attempt IN 1..50 LOOP
    BEGIN
      IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{role}') THEN
        CREATE ROLE {role};
      END IF;
      ALTER ROLE {role} LOGIN PASSWORD '{scram_verifier(password)}' VALID UNTIL 'infinity';
{clear}
      EXIT;
    EXCEPTION WHEN duplicate_object OR unique_violation OR internal_error THEN
      IF attempt = 50 THEN RAISE; END IF;
      PERFORM pg_sleep(0.1);
    END;
  END LOOP;
END
$role$"""


def _reassign(owner: str) -> str:
    return f"""DO $own$
DECLARE name text;
BEGIN
  FOR name IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
    EXECUTE format('ALTER TABLE public.%I OWNER TO {owner}', name);
  END LOOP;
END
$own$"""


def _run(statement: str) -> None:
    # Raw SQL: text() would read the colons of a SCRAM verifier as bind parameters.
    op.get_bind().exec_driver_sql(statement)


def upgrade() -> None:
    for role, password in _role_passwords().items():
        _run(_role_statement(role, password))
    _run(_JOIN_OWNER)
    _run("GRANT USAGE, CREATE ON SCHEMA public TO fa_owner")
    _run(_TEMPORARY.format(change="REVOKE TEMPORARY ON DATABASE %I FROM"))
    _run(_TEMPORARY_GONE)
    _run(_reassign("fa_owner"))
    for table in _RLS_TABLES:
        _run(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        _run(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    for _, statement in _policies():
        _run(statement)
    for statement in _GRANTS:
        _run(statement)


def downgrade() -> None:
    for table, statement in _policies():
        _run(f"DROP POLICY {statement.split()[2]} ON {table}")
    for table in _RLS_TABLES:
        _run(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        _run(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    _run("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM fa_app, fa_worker, fa_eval")
    _run(_reassign("CURRENT_USER"))
    _run("REVOKE USAGE, CREATE ON SCHEMA public FROM fa_owner")
    _run(_TEMPORARY.format(change="GRANT TEMPORARY ON DATABASE %I TO"))
