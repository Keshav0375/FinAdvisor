"""The user's conversations, their messages and the feedback on an answer (arch 06 6.1)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from src import conversations
from src.api.chat import ChatRoute
from src.api.envelope import error_responses
from src.auth.principal import Principal, get_principal, get_principal_session

router = APIRouter(
    prefix="/v1", route_class=ChatRoute, responses=error_responses(401, 421, 429, 503)
)


@router.get("/conversations", operation_id="list_conversations", responses=error_responses(422))
async def list_conversations(
    cursor: str | None = Query(default=None, max_length=conversations.CURSOR_MAX),
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_principal_session),
) -> conversations.ConversationPage:
    return await conversations.list_conversations(session, principal, cursor)


@router.get(
    "/conversations/{conversation_id}",
    operation_id="get_conversation",
    responses=error_responses(404, 422),
)
async def get_conversation(
    conversation_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_principal_session),
) -> conversations.ConversationOut:
    return await conversations.get_conversation(session, principal, conversation_id)


# `exclude_unset`: a stored step has no key for what it did not report, and none is added.
@router.get(
    "/conversations/{conversation_id}/messages",
    operation_id="list_messages",
    responses=error_responses(404, 422),
    response_model_exclude_unset=True,
)
async def list_messages(
    conversation_id: uuid.UUID,
    cursor: str | None = Query(default=None, max_length=conversations.CURSOR_MAX),
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_principal_session),
) -> conversations.MessagePage:
    return await conversations.list_messages(session, principal, conversation_id, cursor)


@router.delete(
    "/conversations/{conversation_id}",
    operation_id="delete_conversation",
    status_code=204,
    response_class=Response,
    responses=error_responses(404, 422),
)
async def delete_conversation(
    conversation_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_principal_session),
) -> None:
    await conversations.delete_conversation(session, principal, conversation_id)


@router.post(
    "/messages/{message_id}/feedback",
    operation_id="send_feedback",
    status_code=204,
    response_class=Response,
    responses=error_responses(404, 413, 422),
)
async def send_feedback(
    message_id: uuid.UUID,
    body: conversations.FeedbackIn,
    request: Request,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_principal_session),
) -> None:
    state = request.app.state
    await conversations.send_feedback(
        session, principal, state.redactor, state.settings.home_cell, message_id, body
    )
