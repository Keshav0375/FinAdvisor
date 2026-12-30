"""The Valkey client (arch 04 4.13)."""

from __future__ import annotations

from valkey.asyncio import Valkey
from valkey.asyncio.retry import Retry
from valkey.backoff import NoBackoff

from src.config import Settings

_CONNECT_TIMEOUT_S = 0.05


def build_valkey(settings: Settings, *, socket_timeout_s: float = 0.05) -> Valkey:
    """A client that connects on first use: 50 ms per socket operation and no retries.

    `socket_timeout_s` is raised only for a blocking read (XREAD, E2-T11).
    """
    url = settings.valkey_url.get_secret_value()
    # valkey-py skips the hostname check of rediss:// unless asked; redis:// refuses the argument.
    tls: dict[str, bool] = (
        {"ssl_check_hostname": True} if url.lower().startswith("rediss://") else {}
    )
    client: Valkey = Valkey.from_url(
        url,
        socket_connect_timeout=_CONNECT_TIMEOUT_S,
        socket_timeout=socket_timeout_s,
        retry=Retry(NoBackoff(), 0),
        **tls,
    )
    return client
