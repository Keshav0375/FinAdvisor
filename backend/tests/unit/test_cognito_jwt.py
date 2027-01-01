"""Cognito ID token verification and the JWKS cache (E1-T4). Local keys, fake JWKS, no network."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import socket
import threading
import time
import uuid
from typing import Any

import httpx
import pytest
import structlog
from cryptography.hazmat.primitives import serialization
from fastapi import Depends
from jwt.exceptions import PyJWKClientConnectionError
from pydantic import ValidationError
from structlog.testing import capture_logs

from src import main
from src.auth.jwt import CognitoVerifier, Identity, build_verifier
from src.auth.principal import Auth, Principal, PrincipalCache, build_auth, get_principal
from src.config import Settings
from src.errors import AuthenticationError, AuthUnavailableError
from src.main import create_app
from src.observability.tracing import user_hash
from tests.helpers import cognito
from tests.helpers.cognito import FakeJwks, claims, make_key, sign

TENANT = uuid.uuid4()
SUB = "user-sub-1"
REQUEST_ID = "99999999-9999-4999-8999-999999999999"  # the edge keeps only a UUID
KEY = make_key("kid-1")
OTHER = make_key("kid-2")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def cognito_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {**cognito.ENV, "JWKS_RETRY_BACKOFF_S": "0"}.items():
        monkeypatch.setenv(name, value)


def settings() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


def verifier(jwks: FakeJwks, clock: Clock | None = None) -> CognitoVerifier:
    built = build_verifier(settings(), clock=clock or Clock())
    assert built is not None
    built.jwks.client.fetch_data = jwks.fetch  # type: ignore[method-assign]
    return built


def token(**overrides: Any) -> str:
    return sign(KEY, claims(TENANT, SUB, **overrides))


async def rejected(value: str) -> None:
    with pytest.raises(AuthenticationError):
        await verifier(FakeJwks([KEY])).verify(value)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unsigned(header: dict[str, str]) -> str:
    body = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims(TENANT, SUB)).encode())}"
    return body + "."


async def test_valid_token_passes() -> None:
    assert await verifier(FakeJwks([KEY])).verify(token()) == Identity(TENANT, SUB)


async def test_wrong_iss_rejected() -> None:
    await rejected(token(iss="https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Other"))


async def test_wrong_aud_rejected() -> None:
    await rejected(token(aud="another-client"))


async def test_aud_list_rejected() -> None:
    await rejected(token(aud=[cognito.CLIENT_ID, "another-client"]))


async def test_wrong_token_use_rejected() -> None:
    await rejected(token(token_use="access"))


async def test_access_token_rejected() -> None:
    await rejected(token(token_use="access", aud=None, client_id=cognito.CLIENT_ID))


async def test_expired_rejected() -> None:
    await rejected(token(exp=1_000_000))


async def test_iat_ahead_of_the_api_clock_passes_and_exp_still_counts() -> None:
    ahead = int(time.time()) + 5
    assert await verifier(FakeJwks([KEY])).verify(token(iat=ahead)) == Identity(TENANT, SUB)
    await rejected(token(iat=ahead, exp=int(time.time()) - 1))


@pytest.mark.parametrize("claim", ["exp", "iss", "aud", "sub", "token_use"])
async def test_missing_claim_rejected(claim: str) -> None:
    await rejected(token(**{claim: None}))


async def test_empty_sub_rejected() -> None:
    await rejected(token(sub=""))


@pytest.mark.parametrize("tenant", [None, "", "not-a-uuid", 7])
async def test_missing_or_bad_tenant_rejected(tenant: object) -> None:
    await rejected(token(**{"custom:tenant_id": tenant}))


async def test_alg_none_rejected() -> None:
    await rejected(_unsigned({"alg": "none", "kid": KEY.kid}))


async def test_alg_hs256_with_public_key_rejected() -> None:
    public = KEY.private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    body = _unsigned({"alg": "HS256", "kid": KEY.kid})[:-1]
    mac = hmac.new(public, body.encode(), hashlib.sha256).digest()
    await rejected(f"{body}.{_b64(mac)}")


async def test_alg_other_than_rs256_rejected_even_with_the_right_key() -> None:
    await rejected(sign(KEY, claims(TENANT, SUB), alg="RS384"))


async def test_bad_signature_rejected() -> None:
    forger = make_key(KEY.kid)
    await rejected(sign(forger, claims(TENANT, SUB)))


@pytest.mark.parametrize("value", ["", "garbage", "a.b.c", _unsigned({"alg": "RS256"})])
async def test_malformed_token_rejected_without_a_fetch(value: str) -> None:
    jwks = FakeJwks([KEY])
    with pytest.raises(AuthenticationError):
        await verifier(jwks).verify(value)
    assert jwks.fetches == 0


# JWKS cache


async def test_unknown_kid_refreshes_jwks() -> None:
    jwks = FakeJwks([KEY])
    check = verifier(jwks)
    await check.verify(token())
    jwks.keys = [KEY, OTHER]
    assert await check.verify(sign(OTHER, claims(TENANT, SUB))) == Identity(TENANT, SUB)
    assert jwks.fetches == 2


async def test_random_kids_do_not_fetch_per_request() -> None:
    jwks, clock = FakeJwks([KEY]), Clock()
    check = verifier(jwks, clock)
    await check.verify(token())

    async def burst() -> None:
        for n in range(20):
            with pytest.raises(AuthenticationError):
                await check.verify(sign(make_fake(n), claims(TENANT, SUB)))

    await burst()
    assert jwks.fetches == 2
    clock.now += settings().jwks_refresh_cooldown_s
    await burst()
    assert jwks.fetches == 3


def make_fake(n: int) -> cognito.Key:
    return cognito.Key(f"random-{n}", OTHER.private)


async def test_concurrent_unknown_kid_fetches_once() -> None:
    jwks = FakeJwks([KEY])
    check = verifier(jwks)
    await check.verify(token())
    jwks.keys = [KEY, OTHER]
    rotated = sign(OTHER, claims(TENANT, SUB))
    await asyncio.gather(*(check.verify(rotated) for _ in range(10)))
    assert jwks.fetches == 2


async def test_known_kid_uses_the_cache_until_its_lifespan_ends() -> None:
    jwks, clock = FakeJwks([KEY]), Clock()
    check = verifier(jwks, clock)
    await check.verify(token())
    clock.now += settings().jwks_cache_ttl_s - 1
    await check.verify(token())
    assert jwks.fetches == 1
    clock.now += 1
    await check.verify(token())
    assert jwks.fetches == 2


async def test_failed_refresh_keeps_the_last_good_keys_for_one_hour() -> None:
    jwks, clock = FakeJwks([KEY]), Clock()
    check = verifier(jwks, clock)
    await check.verify(token())
    jwks.error = PyJWKClientConnectionError("down")
    clock.now += 3599
    assert await check.verify(token()) == Identity(TENANT, SUB)
    fetches = jwks.fetches
    await check.verify(token())  # within the cooldown: no new attempt
    assert jwks.fetches == fetches
    clock.now += 1
    with pytest.raises(AuthUnavailableError):
        await check.verify(token())


@pytest.mark.parametrize(
    "error", [PyJWKClientConnectionError("down"), ValueError("not json"), ConnectionResetError()]
)
async def test_unreachable_jwks_without_keys_is_unavailable(error: Exception) -> None:
    jwks = FakeJwks([KEY], error=error)
    check = verifier(jwks)
    for _ in range(5):
        with pytest.raises(AuthUnavailableError):
            await check.verify(token())
    assert jwks.fetches == settings().jwks_fetch_attempts  # then rate limited


async def test_a_transient_fetch_error_is_retried() -> None:
    jwks = FakeJwks([KEY])
    check = verifier(jwks)

    def flaky() -> dict[str, Any]:
        jwks.fetches += 1
        if jwks.fetches == 1:
            raise PyJWKClientConnectionError("blip")
        return {"keys": [KEY.jwk()]}

    check.jwks.client.fetch_data = flaky  # type: ignore[method-assign]
    assert await check.verify(token()) == Identity(TENANT, SUB)


OCT_KEY = {"kty": "oct", "k": "AAAA", "kid": "kid-1"}


@pytest.mark.parametrize("payload", [{"keys": []}, {"keys": [OCT_KEY]}])
async def test_a_jwks_without_rsa_keys_keeps_the_good_ones(payload: dict[str, Any]) -> None:
    jwks, clock = FakeJwks([KEY]), Clock()
    check = verifier(jwks, clock)
    await check.verify(token())
    check.jwks.client.fetch_data = lambda: payload  # type: ignore[method-assign]
    clock.now += settings().jwks_cache_ttl_s
    assert await check.verify(token()) == Identity(TENANT, SUB)


async def test_refused_connection_is_unavailable() -> None:
    """The real PyJWKClient against a closed loopback port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    real = build_verifier(
        settings().model_copy(update={"cognito_jwks_url": f"http://127.0.0.1:{port}/jwks.json"})
    )
    assert real is not None
    with pytest.raises(AuthUnavailableError):
        await real.verify(token())


def _blocked_refresh(check: CognitoVerifier) -> tuple[threading.Event, threading.Event, list[int]]:
    """A fetch that hangs until `release`, then serves both keys."""
    started, release, fetches = threading.Event(), threading.Event(), []

    def fetch() -> dict[str, Any]:
        fetches.append(1)
        started.set()
        release.wait(5)
        return {"keys": [KEY.jwk(), OTHER.jwk()]}

    check.jwks.client.fetch_data = fetch  # type: ignore[method-assign]
    return started, release, fetches


async def test_a_usable_cached_key_does_not_wait_for_a_running_refresh() -> None:
    clock = Clock()
    check = verifier(FakeJwks([KEY]), clock)
    await check.verify(token())
    started, release, fetches = _blocked_refresh(check)
    clock.now += settings().jwks_cache_ttl_s
    refreshing = asyncio.create_task(check.verify(token()))
    try:
        await asyncio.to_thread(started.wait, 5)
        assert await asyncio.wait_for(check.verify(token()), 1) == Identity(TENANT, SUB)
        unknown = asyncio.create_task(check.verify(sign(OTHER, claims(TENANT, SUB))))
        done, _ = await asyncio.wait([unknown, refreshing], timeout=0.05)
        assert not done  # both wait for the fetch that is running
    finally:
        release.set()
    assert await refreshing == await unknown == Identity(TENANT, SUB)
    assert len(fetches) == 1


async def test_a_key_past_the_stale_limit_waits_for_the_refresh() -> None:
    clock = Clock()
    check = verifier(FakeJwks([KEY]), clock)
    await check.verify(token())
    started, release, _ = _blocked_refresh(check)
    clock.now += settings().jwks_stale_ttl_s
    refreshing = asyncio.create_task(check.verify(token()))
    try:
        await asyncio.to_thread(started.wait, 5)
        second = asyncio.create_task(check.verify(token()))
        done, _ = await asyncio.wait([second], timeout=0.05)
        assert not done
    finally:
        release.set()
    assert await refreshing == await second == Identity(TENANT, SUB)


async def test_fetch_runs_off_the_event_loop() -> None:
    jwks = FakeJwks([KEY])
    await verifier(jwks).verify(token())
    assert jwks.threads != [threading.get_ident()]


async def test_hanging_fetch_is_cut_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWKS_TIMEOUT_S", "0.05")
    monkeypatch.setenv("JWKS_FETCH_ATTEMPTS", "1")
    release = threading.Event()
    check = verifier(FakeJwks([KEY]))
    check.jwks.client.fetch_data = lambda: release.wait(5)  # type: ignore[method-assign]
    try:
        with pytest.raises(AuthUnavailableError):
            await check.verify(token())
    finally:
        release.set()


# Settings


def test_issuer_and_jwks_url_are_derived() -> None:
    config = settings()
    assert config.cognito_issuer == cognito.ISSUER
    assert config.jwks_url == cognito.ISSUER + "/.well-known/jwks.json"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("COGNITO_APP_CLIENT_ID", ""),
        ("COGNITO_REGION", "evil.example/"),
        ("COGNITO_USER_POOL_ID", "pool/../x"),
        ("COGNITO_JWKS_URL", "http://jwks.example.com/keys"),
        ("COGNITO_JWKS_URL", "file:///etc/passwd"),
        ("JWKS_STALE_TTL_S", "10"),
    ],
)
def test_bad_auth_settings_are_refused(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        settings()


def test_https_jwks_url_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COGNITO_JWKS_URL", "https://jwks.example.com/keys")
    assert settings().jwks_url == "https://jwks.example.com/keys"


# Principal cache


def _principal(sub: str) -> Principal:
    return Principal(TENANT, uuid.uuid4(), sub, "advisor", 2, ("US",), "use1-a")


def test_principal_cache_expires_and_is_bounded() -> None:
    clock = Clock()
    cache = PrincipalCache(ttl_s=60, max_entries=2, clock=clock)
    first, second, third = (_principal(sub) for sub in "abc")
    cache.put(first)
    clock.now += 59
    assert cache.get(TENANT, "a") == first
    assert cache.get(uuid.uuid4(), "a") is None
    clock.now += 1
    assert cache.get(TENANT, "a") is None
    for principal in (first, second, third):
        cache.put(principal)
    assert [cache.get(TENANT, sub) for sub in "abc"] == [None, second, third]


def test_principal_cache_ttl_comes_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    assert settings().principal_cache_ttl_s == 60
    monkeypatch.setenv("PRINCIPAL_CACHE_TTL_S", "0")
    auth = build_auth(settings())
    assert isinstance(auth, Auth)
    auth.cache.put(_principal("a"))
    assert auth.cache.get(TENANT, "a") is None


# HTTP


async def _call(auth: Auth | None, headers: dict[str, str]) -> httpx.Response:
    app = create_app()
    app.state.auth = auth

    @app.get("/stub")
    async def stub(principal: Principal = Depends(get_principal)) -> None:
        raise AssertionError("must not be reached")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/stub", headers={"X-Request-Id": REQUEST_ID, **headers})


def _envelope(code: str, message: str, retryable: bool) -> dict[str, Any]:
    error = {"code": code, "message": message, "request_id": REQUEST_ID, "retryable": retryable}
    return {"error": error}


@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer nonsense"}]
)
async def test_missing_or_bad_credentials_are_401(headers: dict[str, str]) -> None:
    response = await _call(build_auth(settings()), headers)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json() == _envelope("UNAUTHENTICATED", "Authentication is required.", False)


async def test_unreachable_jwks_is_503() -> None:
    auth = build_auth(settings())
    assert auth is not None
    jwks = FakeJwks([KEY], error=PyJWKClientConnectionError("down"))
    auth.verifier.jwks.client.fetch_data = jwks.fetch  # type: ignore[method-assign]
    response = await _call(auth, {"Authorization": f"Bearer {token()}"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "UNAVAILABLE"


async def test_unconfigured_auth_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in cognito.ENV:
        monkeypatch.delenv(name)
    assert build_auth(settings()) is None
    response = await _call(None, {"Authorization": f"Bearer {token()}"})
    assert response.status_code == 503


async def test_logs_name_the_caller_by_tenant_and_user_hash_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = build_auth(settings())
    assert auth is not None
    auth.verifier.jwks.client.fetch_data = FakeJwks([KEY]).fetch  # type: ignore[method-assign]
    principal = _principal(SUB)
    auth.cache.put(principal)  # no database needed
    app = create_app()
    app.state.auth = auth

    @app.get("/stub")
    async def stub(who: Principal = Depends(get_principal)) -> None:
        structlog.get_logger().info("in_route")

    @app.get("/boom")
    async def boom(who: Principal = Depends(get_principal)) -> None:
        raise RuntimeError("boom")

    spoofed = {name: "spoofed-id" for name in ("X-User-Id", "X-Tenant-Id", "X-Forwarded-User")}
    bearer = {"Authorization": f"Bearer {token()}", **spoofed}
    monkeypatch.setattr(main, "log", structlog.get_logger())  # an uncached logger to capture
    structlog.contextvars.clear_contextvars()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as entries:
            await client.get("/stub", headers=bearer)
            await client.get("/boom", headers=bearer)
            await client.get("/stub", headers=spoofed)

    named = {"tenant_id": str(TENANT), "user_hash": user_hash(str(principal.user_id))}
    in_route, ok, failed, rejection, anonymous = entries
    assert [e["event"] for e in entries] == [
        "in_route",
        "http_request",
        "unhandled_error",
        "auth_rejected",
        "http_request",
    ]
    for entry in (in_route, ok, failed):
        assert named.items() <= entry.items(), entry
    for entry in (rejection, anonymous):
        assert not {"tenant_id", "user_hash", "user_id"} & entry.keys(), entry
    logged = repr(entries)
    assert "spoofed-id" not in logged and str(principal.user_id) not in logged
