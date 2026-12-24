from __future__ import annotations

import base64
import json
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from tests.spikes import IN_CHECKOUT

if not IN_CHECKOUT:
    pytest.skip("needs the repo checkout", allow_module_level=True)

from scripts.spikes import s_c2_cognito as spike  # noqa: E402

POOL_PREFIX = "us-east-1_fake"
MARKER = "unit-secret-marker"


class ClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(f"{code}: {MARKER}")
        self.response = {"Error": {"Code": code, "Message": MARKER}}


def _jwt(claims: dict[str, Any]) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"head.{payload}.{MARKER}"


class FakeCognito:
    exceptions = SimpleNamespace(ClientError=ClientError)

    def __init__(self, fail_on: str = "", second_user_error: str = "") -> None:
        self.fail_on = fail_on
        self.second_user_error = second_user_error
        self.creates: list[dict[str, Any]] = []
        self.pools: dict[str, dict[str, Any]] = {}
        self.deleted: list[str] = []
        self.clients: list[dict[str, Any]] = []
        self.passwords: list[str] = []

    def _maybe_fail(self, operation: str) -> None:
        if operation == self.fail_on:
            raise ClientError("InternalErrorException")

    def create_user_pool(self, **pool: Any) -> dict[str, Any]:
        pool_id = f"{POOL_PREFIX}{len(self.pools)}"
        self.pools[pool_id] = {**pool, "users": []}
        return {"UserPool": {"Id": pool_id}}

    def delete_user_pool(self, UserPoolId: str) -> None:  # noqa: N803
        self._maybe_fail("delete_user_pool")
        self.deleted.append(UserPoolId)

    def admin_create_user(self, **user: Any) -> None:
        self._maybe_fail("admin_create_user")
        self.creates.append(user)
        pool = self.pools[user["UserPoolId"]]
        assert user["MessageAction"] == "SUPPRESS", "must not send email"
        if pool["users"] and self.second_user_error:
            raise ClientError(self.second_user_error)
        if pool["users"] and "UsernameAttributes" in pool:
            raise ClientError("UsernameExistsException")
        if pool["users"] and "AliasAttributes" in pool:
            raise ClientError("AliasExistsException")
        pool["users"].append(user)

    def create_user_pool_client(self, **client: Any) -> dict[str, Any]:
        self.clients.append(client)
        return {"UserPoolClient": {"ClientId": "app-client"}}

    def admin_set_user_password(self, **kwargs: Any) -> None:
        self.passwords.append(kwargs["Password"])

    def admin_initiate_auth(self, **kwargs: Any) -> dict[str, Any]:
        self._maybe_fail("admin_initiate_auth")
        iss = f"https://cognito-idp.us-east-1.amazonaws.com/{kwargs['UserPoolId']}"
        shared = {"iss": iss, "sub": MARKER}
        return {
            "AuthenticationResult": {
                "IdToken": _jwt(
                    {**shared, "token_use": "id", "aud": "app-client", "custom:tenant_id": MARKER}
                ),
                "AccessToken": _jwt({**shared, "token_use": "access", "client_id": "app-client"}),
            }
        }


def test_s_c2_script_reports_names_and_codes_and_deletes_its_pools() -> None:
    idp = FakeCognito()

    report = spike.run(idp)

    assert report["same_email"] == {
        "email_as_username": "UsernameExistsException",
        "email_alias": "AliasExistsException",
        "distinct_usernames": "ok",
    }
    assert report["tokens"]["id"] == {
        "claims": ["aud", "custom:tenant_id", "iss", "sub", "token_use"],
        "token_use": "id",
        "iss": "https://cognito-idp.<Region>.amazonaws.com/<userPoolId>",
    }
    assert report["tokens"]["access"]["claims"] == ["client_id", "iss", "sub", "token_use"]
    assert idp.deleted == list(idp.pools) and len(idp.deleted) == 3
    printed = json.dumps(report)
    assert MARKER not in printed and idp.passwords[0] not in printed
    # Both users carry one verified email and differ only in tenant.
    for pool_id in idp.pools:
        sent = [
            {a["Name"]: a["Value"] for a in user["UserAttributes"]}
            for user in idp.creates
            if user["UserPoolId"] == pool_id
        ]
        assert sent == [
            {
                "email": "s-c2@example.com",
                "email_verified": "true",
                "custom:tenant_id": tenant,
                "custom:role": "advisor",
            }
            for tenant in ("tenant-a", "tenant-b")
        ]
    for pool in idp.pools.values():
        schema = {a["Name"]: a["Mutable"] for a in pool["Schema"]}
        assert schema == {"tenant_id": False, "role": False}
        assert pool["AdminCreateUserConfig"] == {"AllowAdminCreateUserOnly": True}
    # A user must not be able to change their own tenant or role.
    assert idp.clients[0]["WriteAttributes"] == ["email"]
    assert "custom:tenant_id" in idp.clients[0]["ReadAttributes"]


@pytest.mark.parametrize("operation", ["admin_create_user", "admin_initiate_auth"])
def test_s_c2_script_deletes_the_pool_after_an_error(operation: str) -> None:
    idp = FakeCognito(fail_on=operation)

    with pytest.raises(ClientError):
        spike.run(idp)

    assert idp.deleted == list(idp.pools) and idp.deleted


def test_s_c2_script_does_not_record_another_error_as_the_outcome() -> None:
    idp = FakeCognito(second_user_error="TooManyRequestsException")

    with pytest.raises(ClientError, match="TooManyRequestsException"):
        spike.run(idp)

    assert idp.deleted == list(idp.pools) and idp.deleted


def test_s_c2_script_names_a_pool_it_could_not_delete(capsys: pytest.CaptureFixture[str]) -> None:
    idp = FakeCognito(fail_on="delete_user_pool")

    with pytest.raises(ClientError):
        spike.run(idp)

    error = capsys.readouterr().err
    assert f"{POOL_PREFIX}0" in error and "InternalErrorException" in error
    assert MARKER not in error


def _fake_boto3(monkeypatch: pytest.MonkeyPatch, credentials: object, idp: object) -> list[Any]:
    made: list[Any] = []

    def client(*args: Any, **kwargs: Any) -> object:
        made.append((args, kwargs))
        return idp

    session = SimpleNamespace(get_credentials=lambda: credentials, region_name=None, client=client)
    boto3 = ModuleType("boto3")
    boto3.session = SimpleNamespace(Session=lambda: session)  # type: ignore[attr-defined]
    config = ModuleType("botocore.config")
    config.Config = dict  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setitem(sys.modules, "botocore", ModuleType("botocore"))
    monkeypatch.setitem(sys.modules, "botocore.config", config)
    return made


def test_s_c2_script_exits_clearly_without_boto3(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "boto3", None)

    with pytest.raises(SystemExit, match="boto3 is not installed.*nothing was run"):
        spike.main()


def test_s_c2_script_exits_clearly_without_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    made = _fake_boto3(monkeypatch, None, FakeCognito())

    with pytest.raises(SystemExit, match="no AWS credentials; nothing was run"):
        spike.main()

    assert made == []


def test_s_c2_script_main_prints_the_error_code_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_boto3(monkeypatch, object(), FakeCognito(fail_on="admin_initiate_auth"))

    with pytest.raises(SystemExit) as raised:
        spike.main()

    assert str(raised.value) == (
        "run failed: InternalErrorException; check for leftover finadvisor-s-c2-* user pools"
    )


def test_s_c2_script_main_uses_timeouts_and_no_retries(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    made = _fake_boto3(monkeypatch, object(), FakeCognito())

    spike.main()

    kwargs = made[0][1]
    assert kwargs["region_name"] == "us-east-1"
    assert kwargs["config"] == {
        "connect_timeout": spike.TIMEOUT_S,
        "read_timeout": spike.TIMEOUT_S,
        "retries": {"total_max_attempts": 1},
    }
    out = capsys.readouterr().out
    assert json.loads(out)["tokens"]["access"]["token_use"] == "access"
    assert MARKER not in out
