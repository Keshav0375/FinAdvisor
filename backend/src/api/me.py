"""`GET /v1/me` (arch 06 6.1)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.chat import ChatRoute
from src.api.envelope import error_responses
from src.auth.principal import Principal, display_name, get_principal, get_principal_session

router = APIRouter(
    prefix="/v1", route_class=ChatRoute, responses=error_responses(401, 421, 429, 503)
)


class Me(BaseModel):
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    display_name: str | None
    role: str
    tier: int
    jurisdictions: list[str]


@router.get("/me", operation_id="get_me")
async def get_me(
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_principal_session),
) -> Me:
    return Me(
        user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        display_name=await display_name(session, principal),
        role=principal.role,
        tier=principal.tier,
        jurisdictions=list(principal.jurisdictions),
    )
