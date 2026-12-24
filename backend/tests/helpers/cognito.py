"""Cognito stand-in for tests: local RSA keys, ID tokens and a fake JWKS. No network."""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

REGION = "us-east-1"
POOL_ID = "us-east-1_TestPool"
CLIENT_ID = "test-app-client"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL_ID}"
ENV = {
    "COGNITO_USER_POOL_ID": POOL_ID,
    "COGNITO_APP_CLIENT_ID": CLIENT_ID,
    "COGNITO_REGION": REGION,
}


@dataclass
class Key:
    kid: str
    private: rsa.RSAPrivateKey

    def jwk(self) -> dict[str, Any]:
        public = RSAAlgorithm.to_jwk(self.private.public_key(), as_dict=True)
        return {**public, "kid": self.kid, "use": "sig", "alg": "RS256"}


def make_key(kid: str) -> Key:
    return Key(kid, rsa.generate_private_key(public_exponent=65537, key_size=2048))


@dataclass
class FakeJwks:
    """Takes the place of PyJWKClient.fetch_data; counts the fetches."""

    keys: list[Key]
    error: Exception | None = None
    fetches: int = 0
    threads: list[int] = field(default_factory=list)

    def fetch(self) -> dict[str, Any]:
        self.fetches += 1
        self.threads.append(threading.get_ident())
        if self.error is not None:
            raise self.error
        return {"keys": [key.jwk() for key in self.keys]}


def claims(tenant: uuid.UUID | str, subject: str, **overrides: Any) -> dict[str, Any]:
    """ID token claims; an override of None removes the claim."""
    now = int(time.time())
    values: dict[str, Any] = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "token_use": "id",
        "sub": subject,
        "iat": now,
        "exp": now + 300,
        "custom:tenant_id": str(tenant),
        **overrides,
    }
    return {name: value for name, value in values.items() if value is not None}


def sign(key: Key, payload: dict[str, Any], alg: str = "RS256") -> str:
    return jwt.encode(payload, key.private, algorithm=alg, headers={"kid": key.kid})
