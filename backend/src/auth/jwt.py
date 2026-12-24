"""Cognito ID token verification against a cached JWKS (arch 08 8.2, docs/spikes/S-C2.md)."""

from __future__ import annotations

import asyncio
import random
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

import jwt
import structlog

from src.config import Settings
from src.errors import AuthenticationError, AuthUnavailableError

log = structlog.get_logger()

# Security floor, not a knob: the token header never chooses the algorithm.
ALGORITHMS = ["RS256"]


@dataclass(frozen=True)
class Identity:
    """What a verified token says: who and which tenant, never what they may do."""

    tenant_id: uuid.UUID
    sub: str


class JwksCache:
    """The pool's RSA signing keys.

    PyJWKClient only fetches here: its own cache drops the keys when a refresh fails.
    """

    def __init__(
        self,
        url: str,
        *,
        cache_ttl_s: float,
        stale_ttl_s: float,
        refresh_cooldown_s: float,
        timeout_s: float,
        attempts: int,
        retry_backoff_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = jwt.PyJWKClient(url, cache_jwk_set=False, timeout=timeout_s)
        self._cache_ttl_s = cache_ttl_s
        self._stale_ttl_s = stale_ttl_s
        self._cooldown_s = refresh_cooldown_s
        self._timeout_s = timeout_s
        self._attempts = attempts
        self._backoff_s = retry_backoff_s
        self._clock = clock
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at = float("-inf")
        self._next_fetch = float("-inf")
        self._lock = asyncio.Lock()

    def _fresh(self) -> bool:
        return self._clock() - self._fetched_at < self._cache_ttl_s

    async def key(self, kid: str) -> jwt.PyJWK | None:
        """The key with this kid, or None. Raises AuthUnavailableError with no usable key set."""
        cached = self._keys.get(kid)
        age = self._clock() - self._fetched_at
        # A running refresh does not hold up a key that is still usable.
        if cached and (
            age < self._cache_ttl_s or (self._lock.locked() and age < self._stale_ttl_s)
        ):
            return cached
        async with self._lock:
            stale = not self._fresh()
            now = self._clock()
            if (stale or kid not in self._keys) and now >= self._next_fetch:
                # Set before the await, so a cancelled request does not lift the limit. A
                # successful refresh of an expired set does not count against it.
                previous, self._next_fetch = self._next_fetch, now + self._cooldown_s
                if await self._refresh() and stale:
                    self._next_fetch = previous
            if self._clock() - self._fetched_at >= self._stale_ttl_s:
                raise AuthUnavailableError("no usable JWKS")
            return self._keys.get(kid)

    async def _refresh(self) -> bool:
        for attempt in range(self._attempts):
            if attempt:
                await asyncio.sleep(self._backoff_s * random.uniform(0.5, 1.5))
            try:
                # urllib blocks and its timeout is per socket operation, hence both bounds.
                async with asyncio.timeout(self._timeout_s):
                    keys = await asyncio.to_thread(self.client.get_signing_keys, True)
                usable = {key.key_id: key for key in keys if key.key_type == "RSA" and key.key_id}
                if not usable:
                    raise jwt.PyJWKClientError("no RSA signing key")
            except (jwt.PyJWTError, OSError, ValueError) as exc:
                log.warning("jwks_fetch_failed", error_type=type(exc).__name__)
                continue
            self._keys, self._fetched_at = usable, self._clock()
            return True
        return False


class CognitoVerifier:
    def __init__(self, jwks: JwksCache, issuer: str, client_id: str) -> None:
        self.jwks = jwks
        self._issuer = issuer
        self._client_id = client_id

    async def verify(self, token: str) -> Identity:
        """The identity of a valid ID token; AuthenticationError for anything else."""
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise AuthenticationError("malformed token") from None
        kid = header.get("kid")
        if not kid or not isinstance(kid, str):
            raise AuthenticationError("token has no kid")
        key = await self.jwks.key(kid)
        if key is None:
            raise AuthenticationError("unknown signing key")
        try:
            claims = jwt.decode(
                token,
                key.key,
                algorithms=ALGORITHMS,
                audience=self._client_id,
                issuer=self._issuer,
                # No iat check: it refuses a token issued by a clock just ahead of this one.
                # No leeway either, which would also stretch exp.
                options={
                    "require": ["exp", "iss", "aud", "sub"],
                    "strict_aud": True,
                    "verify_iat": False,
                },
            )
        except jwt.PyJWTError as exc:
            raise AuthenticationError(type(exc).__name__) from None
        if claims.get("token_use") != "id":
            raise AuthenticationError("not an ID token")
        sub = claims["sub"]
        if not sub:
            raise AuthenticationError("empty sub")
        tenant = claims.get("custom:tenant_id")
        if not tenant or not isinstance(tenant, str):
            raise AuthenticationError("no tenant claim")
        try:
            return Identity(uuid.UUID(tenant), sub)
        except ValueError:
            raise AuthenticationError("tenant claim is not a uuid") from None


def build_verifier(
    settings: Settings, clock: Callable[[], float] = time.monotonic
) -> CognitoVerifier | None:
    """None when no Cognito pool is configured."""
    if settings.cognito_app_client_id is None:
        return None
    jwks = JwksCache(
        settings.jwks_url,
        cache_ttl_s=settings.jwks_cache_ttl_s,
        stale_ttl_s=settings.jwks_stale_ttl_s,
        refresh_cooldown_s=settings.jwks_refresh_cooldown_s,
        timeout_s=settings.jwks_timeout_s,
        attempts=settings.jwks_fetch_attempts,
        retry_backoff_s=settings.jwks_retry_backoff_s,
        clock=clock,
    )
    return CognitoVerifier(jwks, settings.cognito_issuer, settings.cognito_app_client_id)
