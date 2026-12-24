"""Spike S-C2: Cognito same email in two tenants, and where custom claims appear. Not product code.

Creates throwaway user pools, one per sign-in setup, and deletes every pool it created.
Prints claim names and error codes only. How to run it, and the result: docs/spikes/S-C2.md.
"""

from __future__ import annotations

import base64
import json
import secrets
import sys
from typing import Any

REGION = "us-east-1"  # ADR-040; AWS_DEFAULT_REGION or the profile region wins
TIMEOUT_S = 10
EMAIL = "s-c2@example.com"
TENANTS = ("tenant-a", "tenant-b")
SAME_EMAIL_REFUSALS = ("UsernameExistsException", "AliasExistsException")
# Sign-in setup (fixed at pool creation) and the two usernames that both carry EMAIL.
SETUPS: dict[str, tuple[dict[str, list[str]], tuple[str, str]]] = {
    "email_as_username": ({"UsernameAttributes": ["email"]}, (EMAIL, EMAIL)),
    "email_alias": ({"AliasAttributes": ["email"]}, ("s-c2-a", "s-c2-b")),
    "distinct_usernames": ({}, ("s-c2-a", "s-c2-b")),
}


def error_code(exc: Exception) -> str:
    """AWS error code, or the class name: messages can echo request values."""
    response = getattr(exc, "response", None) or {}
    return str(response.get("Error", {}).get("Code") or type(exc).__name__)


def create_user(idp: Any, pool_id: str, username: str, tenant: str) -> None:
    attributes = {
        "email": EMAIL,
        "email_verified": "true",
        "custom:tenant_id": tenant,
        "custom:role": "advisor",
    }
    idp.admin_create_user(
        UserPoolId=pool_id,
        Username=username,
        MessageAction="SUPPRESS",
        UserAttributes=[{"Name": name, "Value": value} for name, value in attributes.items()],
    )


def token_claims(idp: Any, pool_id: str, username: str) -> dict[str, Any]:
    """Sign in (stand-in for the code flow) and describe both tokens without their values."""
    client_id = idp.create_user_pool_client(
        UserPoolId=pool_id,
        ClientName="s-c2",
        ExplicitAuthFlows=["ALLOW_ADMIN_USER_PASSWORD_AUTH"],
        ReadAttributes=["email", "email_verified", "custom:tenant_id", "custom:role"],
        WriteAttributes=["email"],
    )["UserPoolClient"]["ClientId"]
    password = secrets.token_urlsafe(24) + "aA1!"
    idp.admin_set_user_password(
        UserPoolId=pool_id, Username=username, Password=password, Permanent=True
    )
    tokens = idp.admin_initiate_auth(
        UserPoolId=pool_id,
        ClientId=client_id,
        AuthFlow="ADMIN_USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": username, "PASSWORD": password},
    )["AuthenticationResult"]

    described = {}
    for name, key in (("id", "IdToken"), ("access", "AccessToken")):
        payload = tokens[key].split(".")[1]
        # Read, not verified: the token came straight from Cognito and is only described.
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        described[name] = {
            "claims": sorted(claims),
            "token_use": claims.get("token_use"),
            "iss": str(claims.get("iss"))
            .replace(pool_id, "<userPoolId>")
            .replace(pool_id.split("_")[0], "<Region>"),
        }
    return described


def run(idp: Any) -> dict[str, Any]:
    report: dict[str, Any] = {"same_email": {}}
    for setup, (sign_in, (first, second)) in SETUPS.items():
        pool_id = idp.create_user_pool(
            PoolName=f"finadvisor-s-c2-{secrets.token_hex(4)}",
            AdminCreateUserConfig={"AllowAdminCreateUserOnly": True},
            Schema=[
                {"Name": name, "AttributeDataType": "String", "Mutable": False}
                for name in ("tenant_id", "role")
            ],
            **sign_in,
        )["UserPool"]["Id"]
        try:
            create_user(idp, pool_id, first, TENANTS[0])
            try:
                create_user(idp, pool_id, second, TENANTS[1])
            except idp.exceptions.ClientError as exc:
                if error_code(exc) not in SAME_EMAIL_REFUSALS:
                    raise  # throttling and the like say nothing about the same email
                report["same_email"][setup] = error_code(exc)
            else:
                report["same_email"][setup] = "ok"
            if setup == "email_as_username":
                report["tokens"] = token_claims(idp, pool_id, first)
        finally:
            try:
                idp.delete_user_pool(UserPoolId=pool_id)
            except Exception as exc:
                print(
                    f"DELETE FAILED ({error_code(exc)}): delete user pool {pool_id} by hand",
                    file=sys.stderr,
                )
                raise
    return report


def main() -> None:
    try:
        import boto3  # not a backend dependency, so only a real run needs it
        from botocore.config import Config
    except ImportError:
        raise SystemExit(
            "boto3 is not installed (see docs/spikes/S-C2.md); nothing was run"
        ) from None
    try:
        session = boto3.session.Session()
        if session.get_credentials() is None:
            raise SystemExit("no AWS credentials; nothing was run")
        idp = session.client(
            "cognito-idp",
            region_name=session.region_name or REGION,
            # One attempt: CreateUserPool is not idempotent, a retry could leave a second pool.
            config=Config(
                connect_timeout=TIMEOUT_S,
                read_timeout=TIMEOUT_S,
                retries={"total_max_attempts": 1},
            ),
        )
        report = run(idp)
    except Exception as exc:
        # A lost CreateUserPool response leaves a pool this script has no id for.
        raise SystemExit(
            f"run failed: {error_code(exc)}; check for leftover finadvisor-s-c2-* user pools"
        ) from None
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
