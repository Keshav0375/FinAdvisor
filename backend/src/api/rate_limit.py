"""Request limits per user and tenant on `POST /v1/chat`, counted in Valkey (arch 06 6.1)."""

from __future__ import annotations

from time import time

import structlog
from fastapi import Depends, Request
from valkey.asyncio import Valkey

from src.auth.principal import Principal, get_principal
from src.config import Settings
from src.errors import ApiError

log = structlog.get_logger()


async def _count(client: Valkey, key: str) -> int:
    async with client.pipeline() as pipe:  # transaction=True: MULTI
        pipe.incr(key)
        pipe.expire(key, 120)
        return int((await pipe.execute())[0])


async def check_rate_limit(client: Valkey, settings: Settings, principal: Principal) -> None:
    now = int(time())
    minute, tenant = now // 60, principal.tenant_id
    try:
        # `or`: a user over the limit is not counted on the tenant key.
        over = (
            await _count(client, f"fa:rl:{tenant}:{principal.user_id}:{minute}")
            > settings.rate_limit_user_per_min
            or await _count(client, f"fa:rl:{tenant}:{minute}") > settings.rate_limit_tenant_per_min
        )
    except Exception as exc:  # fail open (arch 06 6.1); the class only, E8 alarms on this line
        log.warning("rate_limit_unavailable", error_type=type(exc).__name__)
        return
    if over:  # outside the try, or the refusal would be swallowed
        raise ApiError(
            429,
            "RATE_LIMITED",
            "Too many requests. Try again later.",
            True,
            {"Retry-After": str(60 - now % 60)},
        )


async def limit_chat(request: Request, principal: Principal = Depends(get_principal)) -> None:
    await check_rate_limit(request.app.state.valkey, request.app.state.settings, principal)
