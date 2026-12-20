from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Any, cast

import anthropic
import structlog

from src.auth.models import UserClaims
from src.observability.tracing import Span, Tracer, get_prompt_from_langfuse, open_span, user_hash

from .system_prompt import SYSTEM_PROMPT_VERSION, get_system_prompt
from .tools import ToolRegistry
from .types import StreamEvent, ToolCallEvent

log = structlog.get_logger()

MAX_TOKENS = 4096


class FinAdvisorAgent:
    def __init__(
        self,
        client: anthropic.AsyncAnthropic,
        tool_registry: ToolRegistry,
        model: str,
        tracer: Tracer | None = None,
        env_id: str | None = None,
    ) -> None:
        self._client = client
        self._tools = tool_registry
        self._tracer = tracer
        self._model = model
        self._env_id = env_id

    async def run(
        self,
        query: str,
        user: UserClaims,
        *,
        max_iterations: int = 5,
    ) -> AsyncGenerator[StreamEvent, None]:
        # One trace per turn. Message and tool content is sensitive (never sent to Langfuse); the
        # `with` closes the trace on every exit path, including an early close of this generator.
        with open_span(
            self._tracer,
            "finadvisor_query",
            user_id=user_hash(user.sub),
            metadata={
                "tier": user.tier,
                "jurisdictions": user.jurisdictions,
                "prompt_version": SYSTEM_PROMPT_VERSION,
                "env_id": self._env_id,
            },
        ) as turn:
            async for event in self._run_turn(query, user, turn, max_iterations):
                yield event

    async def _run_turn(
        self,
        query: str,
        user: UserClaims,
        turn: Span,
        max_iterations: int,
    ) -> AsyncGenerator[StreamEvent, None]:
        log.info(
            "agent_run_start",
            user=user.sub,
            query_length=len(query),
            max_iterations=max_iterations,
        )

        messages: list[dict[str, Any]] = [{"role": "user", "content": query}]

        # The fetch is a blocking SDK call, so it runs off the event loop.
        versioned_prompt = await asyncio.to_thread(
            get_prompt_from_langfuse, self._tracer, name="finadvisor-system"
        )
        system = versioned_prompt if versioned_prompt else get_system_prompt()

        for iteration in range(max_iterations):
            with turn.child(
                f"iteration_{iteration}", as_type="generation", model=self._model
            ) as generation:
                response = await self._client.messages.create(
                    model=self._model,
                    max_tokens=MAX_TOKENS,
                    system=system,
                    messages=cast(Any, messages),
                    tools=cast(Any, self._tools.to_anthropic_schema()),
                )
                generation.update(
                    usage_details={
                        "input": response.usage.input_tokens,
                        "output": response.usage.output_tokens,
                    },
                    metadata={"stop_reason": response.stop_reason},
                )

            log.info(
                "agent_iteration",
                iteration=iteration,
                stop_reason=response.stop_reason,
                usage={
                    "input_tokens": response.usage.input_tokens,
                    "output_tokens": response.usage.output_tokens,
                },
            )

            if response.stop_reason == "tool_use":
                tool_results: list[dict[str, Any]] = []

                for block in response.content:
                    if block.type == "tool_use":
                        yield StreamEvent(
                            type="tool_call",
                            tool_call=ToolCallEvent(
                                tool_name=block.name,
                                tool_input=block.input,
                                tool_use_id=block.id,
                            ),
                        )

                        with turn.child(f"tool_{block.name}"):
                            try:
                                result = await self._tools.execute(
                                    name=block.name,
                                    input_data=block.input,
                                    user=user,
                                )
                            except Exception as exc:
                                log.error(
                                    "tool_execution_error",
                                    tool=block.name,
                                    error=str(exc),
                                )
                                result = f'{{"error": "{exc!s}"}}'

                        yield StreamEvent(type="tool_result", content=result)

                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": block.id,
                                "content": result,
                            }
                        )

                messages.append({"role": "assistant", "content": response.content})
                messages.append({"role": "user", "content": tool_results})
            else:
                final_text = "".join(b.text for b in response.content if hasattr(b, "text"))

                turn.update(metadata={"iterations": iteration + 1})

                log.info(
                    "agent_run_complete",
                    iterations=iteration + 1,
                    response_length=len(final_text),
                )

                yield StreamEvent(type="text", content=final_text)
                return

        log.warning("agent_max_iterations", max_iterations=max_iterations)
        yield StreamEvent(
            type="error",
            content="Max reasoning iterations reached. Please simplify your query.",
        )
