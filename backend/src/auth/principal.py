"""Who a request is for, and its database session scoped to that principal (arch 05-1 5.11).

Entitlements come from `users`, never from the token (arch 08 8.2 item 3).
"""

from __future__ import annotations

import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import structlog
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.auth.jwt import CognitoVerifier, Identity, build_verifier
from src.config import Settings
from src.errors import AuthenticationError, AuthUnavailableError, WrongCellError
from src.observability.tracing import user_hash

_bearer = HTTPBearer(auto_error=False)

# set_config(..., true) is transaction-local, so a pooled connection never carries a principal on.
_SETTINGS = ("tenant_id", "user_id", "role", "tier", "jurisdictions")
_SET_SQL = "SELECT " + ", ".join(f"set_config('app.{n}', :{n}, true)" for n in _SETTINGS)
_SET = text(_SET_SQL)
# The lookup alone also sets app.idp_sub, which the policy users_lookup (0004) reads.
_SET_LOOKUP = text(_SET_SQL + ", set_config('app.idp_sub', :idp_sub, true)")
_USER = text(
    "SELECT u.id, u.role, u.tier, u.jurisdictions, t.home_cell "
    "FROM users u JOIN tenants t ON t.id = u.tenant_id "
    "WHERE u.tenant_id = :tenant_id AND u.idp_sub = :idp_sub"
)
# The id is tested too: the policy shows an admin every user of the tenant.
_DISPLAY_NAME = text("SELECT display_name FROM users WHERE tenant_id = :t AND id = :u")


@dataclass(frozen=True)
class Principal:
    tenant_id: uuid.UUID
    user_id: uuid.UUID  # users.id, not the token's sub
    sub: str
    role: str
    tier: int
    jurisdictions: tuple[str, ...]
    home_cell: str = ""  # tenants.home_cell; unset matches no cell, so get_principal refuses it


class PrincipalCache:
    """Bounded and short-lived: the TTL is how long a revoked entitlement can live on."""

    def __init__(
        self, ttl_s: float, max_entries: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._ttl_s = ttl_s
        self._max_entries = max_entries
        self._clock = clock
        self._entries: OrderedDict[tuple[uuid.UUID, str], tuple[float, Principal]] = OrderedDict()

    def get(self, tenant_id: uuid.UUID, sub: str) -> Principal | None:
        expires, principal = self._entries.get((tenant_id, sub), (0.0, None))
        return principal if self._clock() < expires else None

    def put(self, principal: Principal) -> None:
        key = (principal.tenant_id, principal.sub)
        self._entries.pop(key, None)
        self._entries[key] = (self._clock() + self._ttl_s, principal)
        if len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)


@dataclass(frozen=True)
class Auth:
    verifier: CognitoVerifier
    cache: PrincipalCache
    home_cell: str  # the running cell (HOME_CELL)


def build_auth(settings: Settings) -> Auth | None:
    """None when no Cognito pool is configured: protected routes then answer 503."""
    verifier = build_verifier(settings)
    if verifier is None:
        return None
    cache = PrincipalCache(settings.principal_cache_ttl_s, settings.principal_cache_max_entries)
    return Auth(verifier, cache, settings.home_cell)


async def _load(db: async_sessionmaker[AsyncSession], identity: Identity) -> Principal | None:
    params = {"tenant_id": str(identity.tenant_id), "idp_sub": identity.sub}
    neutral = {"user_id": str(uuid.UUID(int=0)), "role": "", "tier": "0", "jurisdictions": ""}
    async with db() as session, session.begin():
        await session.execute(_SET_LOOKUP, {**params, **neutral})
        row = (await session.execute(_USER, params)).one_or_none()
    if row is None:
        return None
    return Principal(
        identity.tenant_id,
        row.id,
        identity.sub,
        row.role,
        row.tier,
        tuple(row.jurisdictions),
        row.home_cell,
    )


async def get_principal(
    request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)
) -> Principal:
    """The verified caller. No X-User-Id, X-Tenant-Id or X-Forwarded-User is read."""
    auth: Auth | None = getattr(request.app.state, "auth", None)
    if auth is None:
        raise AuthUnavailableError("authentication is not configured")
    if credentials is None:
        raise AuthenticationError("no bearer token")
    identity = await auth.verifier.verify(credentials.credentials)
    principal = auth.cache.get(identity.tenant_id, identity.sub)
    if principal is None:
        principal = await _load(request.app.state.db, identity)
        if principal is None:
            raise AuthenticationError("unknown user")
        auth.cache.put(principal)
    # Logs name the caller by tenant and hash, never a raw user id (arch 09 9.2). The api edge adds
    # `request.state.log_ids` to its request and error lines.
    request.state.log_ids = {
        "tenant_id": str(principal.tenant_id),
        "user_hash": user_hash(str(principal.user_id)),
    }
    structlog.contextvars.bind_contextvars(**request.state.log_ids)
    # After the cache, and before any request session: the lookup is the only query (arch 05 5.7).
    if principal.home_cell != auth.home_cell:
        raise WrongCellError("tenant is homed in another cell")
    return principal


def scope_session(session: AsyncSession, principal: Principal) -> None:
    """Every transaction this session begins gets the principal's settings."""
    params = {
        "tenant_id": str(principal.tenant_id),
        "user_id": str(principal.user_id),
        "role": principal.role,
        "tier": str(principal.tier),
        "jurisdictions": ",".join(principal.jurisdictions),
    }

    def apply(_session: Any, _transaction: Any, connection: Any) -> None:
        connection.execute(_SET, params)

    event.listen(session.sync_session, "after_begin", apply)


async def get_principal_session(
    request: Request, principal: Principal = Depends(get_principal)
) -> AsyncIterator[AsyncSession]:
    """The request's database session. The caller commits; closing rolls back the rest."""
    async with request.app.state.db() as session:
        scope_session(session, principal)
        yield session


async def display_name(session: AsyncSession, principal: Principal) -> str | None:
    params = {"t": principal.tenant_id, "u": principal.user_id}
    name: str | None = (await session.execute(_DISPLAY_NAME, params)).scalar_one_or_none()
    return name
