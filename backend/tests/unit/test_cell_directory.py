"""The signed cell directory and the running cell (E1-T11)."""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi import Depends, FastAPI

from src import cells
from src.auth.principal import Principal, build_auth, get_principal
from src.config import Settings
from src.errors import DirectoryInvalid
from src.main import create_app, lifespan
from tests.helpers import cognito
from tests.helpers.cognito import FakeJwks, claims, make_key
from tests.helpers.cognito import sign as sign_token
from tests.spikes import IN_CHECKOUT

FILES = ("directory.json", "directory.pub", "directory.sig")
REQUEST_ID = "99999999-9999-4999-8999-999999999999"  # the edge keeps only a UUID


def _copy(folder: Path) -> Path:
    for name in FILES:
        shutil.copy(cells.CELLS_DIR / name, folder / name)
    return folder


async def _start() -> None:
    with (
        patch("src.main.build_engine", return_value=MagicMock()),
        patch("src.main.create_redactor", return_value=MagicMock()),
    ):
        async with lifespan(FastAPI()):
            pass


@pytest.mark.parametrize("tampered", [*FILES, None])
async def test_signature_checked(
    tampered: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cells, "CELLS_DIR", _copy(tmp_path))
    if tampered is None:  # the committed files load and the api starts
        assert "use1-a" in cells.load_directory()
        await _start()
        return
    original = (tmp_path / tampered).read_bytes()
    # The newline after the PEM END line is outside the key block, so no reader checks that byte.
    covered = len(original) - (tampered == "directory.pub")
    for index in range(covered):
        content = bytearray(original)
        content[index] = ord("B") if content[index] == ord("A") else ord("A")
        (tmp_path / tampered).write_bytes(bytes(content))
        with pytest.raises(DirectoryInvalid):
            await _start()


def test_missing_file_is_invalid(tmp_path: Path) -> None:
    with pytest.raises(DirectoryInvalid):
        cells.load_directory(tmp_path)


@pytest.mark.skipif(not IN_CHECKOUT, reason="needs the repo checkout (scripts/)")
def test_sign_script_writes_the_public_key_and_signature_only(tmp_path: Path) -> None:
    from scripts.sign_cell_directory import sign

    (tmp_path / "directory.json").write_text('{"use1-b": {}}\n')
    sign(tmp_path)
    assert sorted(path.name for path in tmp_path.iterdir()) == list(FILES)
    assert b"PRIVATE" not in b"".join(path.read_bytes() for path in tmp_path.iterdir())
    assert cells.load_directory(tmp_path) == {"use1-b": {}}


async def test_unknown_running_cell_refuses_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME_CELL", "use1-b")
    with pytest.raises(DirectoryInvalid, match="HOME_CELL"):
        await _start()


async def test_cached_principal_of_another_cell_gets_421(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in cognito.ENV.items():
        monkeypatch.setenv(name, value)
    auth = build_auth(Settings(_env_file=None))  # type: ignore[call-arg]
    assert auth is not None
    key = make_key("kid-1")
    auth.verifier.jwks.client.fetch_data = FakeJwks([key]).fetch  # type: ignore[method-assign]
    tenant = uuid.uuid4()
    auth.cache.put(Principal(tenant, uuid.uuid4(), "sub", "advisor", 2, ("US",), "use1-b"))
    app = create_app()
    app.state.auth = auth  # no app.state.db: a cached principal needs no database

    @app.get("/stub")
    async def stub(principal: Principal = Depends(get_principal)) -> None:
        raise AssertionError("must not be reached")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"Authorization": f"Bearer {sign_token(key, claims(tenant, 'sub'))}"}
        response = await client.get("/stub", headers={"X-Request-Id": REQUEST_ID, **headers})
    assert response.status_code == 421
    assert "WWW-Authenticate" not in response.headers
    assert response.json() == {
        "error": {
            "code": "WRONG_CELL",
            "message": "This request was sent to the wrong cell.",
            "request_id": REQUEST_ID,
            "retryable": False,
        }
    }
