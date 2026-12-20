"""Tracing wrapper (E0-T8): real Langfuse SDK 5.x, an in-memory OTel exporter and an in-process
OTLP receiver. The Langfuse class is never replaced by a MagicMock; the autospec test checks the
wrapper against the installed SDK's real method names and signatures.

Why two capture points: the in-memory exporter sees spans as the SDK creates them (before the
`mask_otel_spans` hook, which sits in Langfuse's own exporter), so it proves capture-off. The OTLP
receiver sees the bytes after masking, so it proves the hook ran. No test touches the network beyond
127.0.0.1.
"""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import langfuse
import pytest
from langfuse import LangfuseGeneration, LangfuseSpan
from langfuse.types import MaskOtelSpansParams, MaskOtelSpansResult, OtelSpanData, OtelSpanPatch
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from scripts.spike_langfuse_v5 import OtlpSink, spans_from_bodies
from src.agent.orchestrator import FinAdvisorAgent
from src.agent.types import StreamEvent
from src.config import Settings
from src.observability import tracing
from src.observability.tracing import (
    REDACTED,
    Span,
    SpanMasker,
    Tracer,
    get_prompt_from_langfuse,
    init_tracing,
    open_span,
    user_hash,
)
from src.pii.fallback import RegexRedactor

from .conftest import SARAH_CHEN
from .test_agent import _mock_response, _mock_text_block, _mock_tool_use_block

INPUT_KEY = "langfuse.observation.input"
OUTPUT_KEY = "langfuse.observation.output"
SSN = "ssn 123-45-6789"
EMAIL = "jane@example.com"
SRC_DIR = Path(__file__).resolve().parent.parent / "src"


# --- helpers -------------------------------------------------------------------------------------


class _LogRecorder:
    """Stands in for the module logger (its cached structlog processors ignore capture_logs)."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    def __getattr__(self, level: str) -> Any:
        def record(event: str, **fields: Any) -> None:
            self.events.append((level, event, fields))

        return record

    def named(self, event: str) -> list[dict[str, Any]]:
        return [fields for _level, name, fields in self.events if name == event]


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> _LogRecorder:
    recorder = _LogRecorder()
    monkeypatch.setattr(tracing, "log", recorder)
    return recorder


def _enable_langfuse(monkeypatch: pytest.MonkeyPatch, host: str) -> Settings:
    """Settings with Langfuse on. The public key is unique per call: the SDK keeps one client per
    public key for the process, so a shared key would hand a later test an earlier test's client."""
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_HOST", host)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"unit-pk-{uuid.uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "unit-lf-secret")
    return Settings(_env_file=None)  # type: ignore[call-arg]


class RealTracer:
    def __init__(self, tracer: Tracer, exporter: InMemorySpanExporter, sink: OtlpSink) -> None:
        self.tracer = tracer
        self.exporter = exporter
        self.sink = sink

    def created_spans(self) -> list[ReadableSpan]:
        """Spans as the SDK built them (before masking)."""
        return list(self.exporter.get_finished_spans())

    def exported_spans(self) -> list[dict[str, Any]]:
        """Spans as received over OTLP (after masking)."""
        self.tracer.flush()
        return spans_from_bodies(list(self.sink.bodies))

    def exported_bytes(self) -> bytes:
        self.tracer.flush()
        return b"".join(self.sink.bodies)


@pytest.fixture
def real(monkeypatch: pytest.MonkeyPatch) -> Iterator[RealTracer]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with OtlpSink() as sink:
        settings = _enable_langfuse(monkeypatch, sink.url)
        tracer = init_tracing(settings, tracer_provider=provider)
        assert tracer is not None
        # The receiver is not a prompt server: answer the agent's prompt fetch at once (the SDK
        # would otherwise retry for seconds) and let the agent use its built-in prompt.
        monkeypatch.setattr(tracer._client, "get_prompt", MagicMock(side_effect=OSError("no")))
        yield RealTracer(tracer, exporter, sink)
        tracer.shutdown()


def _by_name(spans: list[ReadableSpan], name: str) -> ReadableSpan:
    return next(span for span in spans if span.name == name)


def _agent(tracer: Tracer | None, client: AsyncMock, *, tool: bool = False) -> FinAdvisorAgent:
    registry = MagicMock()
    registry.to_anthropic_schema.return_value = []
    registry.execute = AsyncMock(return_value='{"results": []}')
    return FinAdvisorAgent(client=client, tool_registry=registry, model="test-model", tracer=tracer)


def _llm(*responses: MagicMock) -> AsyncMock:
    client = AsyncMock()
    client.messages.create = AsyncMock(side_effect=list(responses))
    return client


def _tool_then_answer() -> AsyncMock:
    return _llm(
        _mock_response(
            "tool_use", [_mock_tool_use_block("search_firm_kb", {"query": f"client {SSN}"})]
        ),
        _mock_response("end_turn", [_mock_text_block(f"Answer for {EMAIL}.")]),
    )


async def _run(agent: FinAdvisorAgent) -> list[StreamEvent]:
    return [event async for event in agent.run(f"question {SSN}", SARAH_CHEN)]


class _ExplodingClient:
    """A Langfuse client whose every attribute access raises (an SDK that is broken)."""

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(f"boom {SSN}")


class _ExplodingObservation:
    """An observation whose every method raises."""

    def update(self, **_kwargs: Any) -> None:
        raise RuntimeError(f"boom {SSN}")

    start_observation = update
    end = update


class _ClientWithExplodingSpans:
    def start_observation(self, **_kwargs: Any) -> _ExplodingObservation:
        return _ExplodingObservation()

    def flush(self) -> None:
        raise RuntimeError(f"boom {SSN}")

    shutdown = flush
    get_prompt = flush


# --- AC1: capture off on sensitive spans ---------------------------------------------------------


def test_sensitive_span_exports_no_input_or_output(real: RealTracer) -> None:
    with real.tracer.traced("x", sensitive=True) as root:
        root.update(input_data=SSN, output_data="the answer")
        with root.child("y", sensitive=True) as inner:
            inner.update(input_data=SSN, output_data=f"reply to {SSN}")

    spans = real.created_spans()
    assert {span.name for span in spans} >= {"x", "y"}
    for span in spans:
        assert INPUT_KEY not in span.attributes
        assert OUTPUT_KEY not in span.attributes
        assert "123-45-6789" not in repr(dict(span.attributes))


def test_non_sensitive_span_records_input_and_output(real: RealTracer) -> None:
    with real.tracer.traced("plain", sensitive=False) as span:
        span.update(input_data="hello", output_data="world")

    attrs = _by_name(real.created_spans(), "plain").attributes
    assert attrs is not None
    assert attrs[INPUT_KEY] == "hello"
    assert attrs[OUTPUT_KEY] == "world"


def test_sensitive_is_the_default(real: RealTracer) -> None:
    with real.tracer.traced("default") as span:
        span.update(input_data=SSN, output_data=SSN)

    assert INPUT_KEY not in (_by_name(real.created_spans(), "default").attributes or {})


# --- AC2: masking runs before export -------------------------------------------------------------


def test_non_sensitive_span_is_masked_before_export(real: RealTracer) -> None:
    with real.tracer.traced("plain", sensitive=False) as span:
        span.update(
            input_data=f"mail {EMAIL}", output_data=f"phone {SSN}", metadata={"note": EMAIL}
        )

    # The SDK built the span with the raw value (so the hook has something to mask) ...
    created = _by_name(real.created_spans(), "plain").attributes or {}
    assert EMAIL in str(created[INPUT_KEY])

    # ... and the bytes that left the process carry the redacted text only.
    exported = _by_name_exported(real.exported_spans(), "plain")
    assert "[EMAIL_REDACTED]" in exported[INPUT_KEY]
    assert "[SSN_REDACTED]" in exported[OUTPUT_KEY]
    assert EMAIL not in repr(exported)
    assert EMAIL.encode() not in real.exported_bytes()
    assert b"123-45-6789" not in real.exported_bytes()


def _by_name_exported(spans: list[dict[str, Any]], name: str) -> dict[str, str]:
    attributes: dict[str, str] = next(s["attributes"] for s in spans if s["name"] == name)
    return attributes


def _spans(attributes: dict[str, Any]) -> MaskOtelSpansParams:
    span = OtelSpanData(
        trace_id="t" * 32,
        span_id="s" * 16,
        parent_span_id=None,
        name="n",
        instrumentation_scope_name="langfuse",
        instrumentation_scope_version=None,
        attributes=MappingProxyType(attributes),
        resource_attributes=MappingProxyType({}),
    )
    return MaskOtelSpansParams(spans={tracing_identifier(span): span})


def tracing_identifier(span: OtelSpanData) -> Any:
    from langfuse.types import OtelSpanIdentifier

    return OtelSpanIdentifier(trace_id=span.trace_id, span_id=span.span_id)


def _patch_of(result: MaskOtelSpansResult) -> OtelSpanPatch:
    (patch_,) = result.span_patches.values()
    assert patch_ is not None
    return patch_


class TestSpanMasker:
    def test_masks_content_attributes(self) -> None:
        masker = SpanMasker(RegexRedactor())
        attributes = {
            INPUT_KEY: f"mail {EMAIL}",
            OUTPUT_KEY: SSN,
            "langfuse.observation.metadata.note": f"call 555-123-4567 {EMAIL}",
            "langfuse.observation.status_message": EMAIL,
        }

        patch_ = _patch_of(masker(params=_spans(attributes)))

        assert set(patch_.set_attributes) == set(attributes)
        assert "[EMAIL_REDACTED]" in patch_.set_attributes[INPUT_KEY]
        assert "[SSN_REDACTED]" in patch_.set_attributes[OUTPUT_KEY]
        assert EMAIL not in repr(dict(patch_.set_attributes))

    def test_masks_sequences_of_strings(self) -> None:
        masker = SpanMasker(RegexRedactor())

        patch_ = _patch_of(masker(params=_spans({"gen_ai.prompt.0.content": [EMAIL, "fine"]})))

        assert patch_.set_attributes["gen_ai.prompt.0.content"] == ["[EMAIL_REDACTED]", "fine"]

    def test_leaves_other_attributes_and_clean_values_alone(self) -> None:
        masker = SpanMasker(RegexRedactor())
        attributes = {
            "langfuse.observation.model.name": "claude-sonnet-4-20250514",
            "langfuse.observation.type": "generation",
            "langfuse.observation.usage_details": 12,
            INPUT_KEY: "nothing sensitive here",
        }

        result = masker(params=_spans(attributes))

        assert dict(result.span_patches) == {}

    def test_value_that_cannot_be_redacted_becomes_redacted(self, logs: _LogRecorder) -> None:
        redactor = MagicMock()
        redactor.redact.side_effect = RuntimeError(f"boom {SSN}")
        masker = SpanMasker(redactor)

        patch_ = _patch_of(masker(params=_spans({INPUT_KEY: SSN, OUTPUT_KEY: SSN})))

        assert patch_.set_attributes == {INPUT_KEY: REDACTED, OUTPUT_KEY: REDACTED}
        assert len(logs.named("tracing_error")) == 1
        assert "123-45-6789" not in repr(logs.events)

    def test_hook_failure_deletes_content_and_never_raises(self, logs: _LogRecorder) -> None:
        masker = SpanMasker(RegexRedactor())
        params = _spans({INPUT_KEY: SSN, "langfuse.observation.type": "span"})

        with patch.object(masker, "_patch_for", side_effect=RuntimeError(f"boom {SSN}")):
            patch_ = _patch_of(masker(params=params))

        assert tuple(patch_.delete_attributes) == (INPUT_KEY,)
        assert len(logs.named("tracing_error")) == 1
        assert "123-45-6789" not in repr(logs.events)

    def test_total_failure_returns_an_empty_result(self, logs: _LogRecorder) -> None:
        masker = SpanMasker(RegexRedactor())

        class Hostile:
            @property
            def spans(self) -> Any:
                raise RuntimeError("boom")

        result = masker(params=Hostile())  # type: ignore[arg-type]

        assert isinstance(result, MaskOtelSpansResult)
        assert dict(result.span_patches) == {}
        assert len(logs.named("tracing_error")) == 1

    def test_logs_a_failure_only_once(self, logs: _LogRecorder) -> None:
        masker = SpanMasker(RegexRedactor())
        with patch.object(masker, "_patch_for", side_effect=RuntimeError("boom")):
            masker(params=_spans({INPUT_KEY: SSN}))
            masker(params=_spans({INPUT_KEY: SSN}))

        assert len(logs.named("tracing_error")) == 1


# --- AC3: disabled / demo mode ------------------------------------------------------------------


def test_init_tracing_disabled_returns_none_and_builds_no_client() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.langfuse_enabled is False

    with patch.object(langfuse, "Langfuse", side_effect=AssertionError("must not be built")):
        assert init_tracing(settings) is None


def test_init_tracing_without_keys_is_a_clean_noop(
    monkeypatch: pytest.MonkeyPatch, logs: _LogRecorder
) -> None:
    settings = _enable_langfuse(monkeypatch, "http://127.0.0.1:9")
    object.__setattr__(settings, "langfuse_secret_key", None)

    with patch.object(langfuse, "Langfuse", side_effect=AssertionError("must not be built")):
        assert init_tracing(settings) is None

    assert logs.named("langfuse_skipped")


def test_init_tracing_constructor_failure_returns_none(
    monkeypatch: pytest.MonkeyPatch, logs: _LogRecorder
) -> None:
    settings = _enable_langfuse(monkeypatch, "http://127.0.0.1:9")

    with patch.object(langfuse, "Langfuse", side_effect=RuntimeError("boom")):
        assert init_tracing(settings) is None

    assert logs.named("tracing_error")[0]["op"] == "init"


def test_init_tracing_passes_spike_parameter_names(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _enable_langfuse(monkeypatch, "http://127.0.0.1:9")
    provider = TracerProvider()

    with patch.object(langfuse, "Langfuse", autospec=True) as client_class:
        tracer = init_tracing(settings, tracer_provider=provider)

    assert tracer is not None
    kwargs = client_class.call_args.kwargs
    assert kwargs["base_url"] == "http://127.0.0.1:9"
    assert kwargs["public_key"] == settings.langfuse_public_key
    assert kwargs["secret_key"] == "unit-lf-secret"
    assert isinstance(kwargs["mask_otel_spans"], SpanMasker)
    assert kwargs["tracer_provider"] is provider
    assert "host" not in kwargs


async def test_agent_turn_completes_without_a_tracer() -> None:
    client = _llm(_mock_response("end_turn", [_mock_text_block("Answer.")]))

    events = await _run(_agent(None, client))

    assert [e.type for e in events] == ["text"]
    assert events[0].content == "Answer."


async def test_lifespan_boots_without_langfuse_keys() -> None:
    from fastapi import FastAPI

    from src.main import lifespan

    app = FastAPI()
    with (
        patch("src.main.build_engine", return_value=MagicMock()),
        patch("src.main.VoyageEmbeddings", return_value=MagicMock()),
        patch("src.main.create_redactor", return_value=MagicMock()),
        patch.object(langfuse, "Langfuse", side_effect=AssertionError("must not be built")),
    ):
        async with lifespan(app):
            assert app.state.tracer is None


async def test_lifespan_initialises_and_shuts_down_the_tracer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI

    from src.main import lifespan

    tracer = MagicMock()
    app = FastAPI()
    with (
        patch("src.main.build_engine", return_value=MagicMock()),
        patch("src.main.VoyageEmbeddings", return_value=MagicMock()),
        patch("src.main.create_redactor", return_value=MagicMock()),
        patch("src.main.init_tracing", return_value=tracer) as init,
    ):
        async with lifespan(app):
            assert app.state.tracer is tracer
        init.assert_called_once()

    tracer.shutdown.assert_called_once_with()


def test_get_tracer_reads_app_state() -> None:
    from src.dependencies import get_tracer

    request = MagicMock()
    request.app.state.tracer = "the-tracer"
    assert get_tracer(request) == "the-tracer"


# --- AC4: a tracing failure never fails a chat (G-15 regression) ---------------------------------


async def test_agent_turn_survives_a_client_that_raises_on_every_call(
    logs: _LogRecorder,
) -> None:
    tracer = Tracer(_ExplodingClient())

    events = await _run(_agent(tracer, _tool_then_answer()))

    assert [e.type for e in events] == ["tool_call", "tool_result", "text"]
    assert events[-1].content == f"Answer for {EMAIL}."
    assert logs.named("tracing_error")
    assert "123-45-6789" not in repr(logs.named("tracing_error"))


async def test_agent_turn_survives_observations_that_raise_on_every_call(
    logs: _LogRecorder,
) -> None:
    tracer = Tracer(_ClientWithExplodingSpans())

    events = await _run(_agent(tracer, _tool_then_answer()))

    assert [e.type for e in events] == ["tool_call", "tool_result", "text"]
    tracer.flush()
    tracer.shutdown()
    assert get_prompt_from_langfuse(tracer, fallback="fallback prompt") == "fallback prompt"
    ops = {fields["op"] for fields in logs.named("tracing_error")}
    assert {"update", "child", "end", "flush", "shutdown"} <= ops
    assert "123-45-6789" not in repr(logs.named("tracing_error"))


async def test_agent_turn_survives_a_broken_export_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real SDK, exporter pointed at a receiver that is gone: the turn is unaffected."""
    with OtlpSink() as sink:
        settings = _enable_langfuse(monkeypatch, sink.url)
    tracer = init_tracing(settings, tracer_provider=TracerProvider())
    assert tracer is not None

    events = await _run(_agent(tracer, _tool_then_answer()))

    assert [e.type for e in events] == ["tool_call", "tool_result", "text"]


async def test_llm_error_still_propagates_and_spans_close(real: RealTracer) -> None:
    client = AsyncMock()
    client.messages.create = AsyncMock(side_effect=RuntimeError("llm down"))

    with pytest.raises(RuntimeError, match="llm down"):
        await _run(_agent(real.tracer, client))

    spans = real.created_spans()
    assert {span.name for span in spans} == {"finadvisor_query", "iteration_0"}
    assert _by_name(spans, "iteration_0").attributes["langfuse.observation.level"] == "ERROR"


async def test_early_close_of_the_turn_ends_its_spans(real: RealTracer) -> None:
    agent = _agent(real.tracer, _tool_then_answer())

    stream = agent.run("question", SARAH_CHEN)
    first = await stream.__anext__()
    await stream.aclose()

    assert first.type == "tool_call"
    assert {span.name for span in real.created_spans()} >= {"finadvisor_query", "iteration_0"}


# --- the agent's trace shape ---------------------------------------------------------------------


async def test_agent_turn_records_one_trace_generation_per_iteration_span_per_tool(
    real: RealTracer,
) -> None:
    events = await _run(_agent(real.tracer, _tool_then_answer()))

    assert [e.type for e in events] == ["tool_call", "tool_result", "text"]
    spans = real.created_spans()
    names = [span.name for span in spans]
    assert sorted(names) == [
        "finadvisor_query",
        "iteration_0",
        "iteration_1",
        "tool_search_firm_kb",
    ]
    root = _by_name(spans, "finadvisor_query")
    assert root.parent is None
    for name in ("iteration_0", "iteration_1", "tool_search_firm_kb"):
        child = _by_name(spans, name)
        assert child.parent is not None
        assert child.parent.span_id == root.context.span_id
    assert root.attributes["user.id"] == user_hash(SARAH_CHEN.sub)
    assert SARAH_CHEN.sub not in repr(dict(root.attributes))
    generation = _by_name(spans, "iteration_0").attributes
    assert generation["langfuse.observation.type"] == "generation"
    assert generation["langfuse.observation.model.name"] == "test-model"
    assert "langfuse.observation.usage_details" in generation


async def test_agent_turn_metadata_carries_env_id(real: RealTracer) -> None:
    agent = _agent(real.tracer, _tool_then_answer())
    agent._env_id = "dev"
    await _run(agent)

    root = _by_name(real.created_spans(), "finadvisor_query")
    assert root.attributes["langfuse.observation.metadata.env_id"] == '"dev"'


async def test_agent_turn_exports_no_message_or_tool_content(real: RealTracer) -> None:
    await _run(_agent(real.tracer, _tool_then_answer()))

    for span in real.created_spans():
        assert INPUT_KEY not in span.attributes
        assert OUTPUT_KEY not in span.attributes
        assert "123-45-6789" not in repr(dict(span.attributes))
        assert EMAIL not in repr(dict(span.attributes))
    exported = real.exported_bytes()
    assert exported
    assert b"123-45-6789" not in exported
    assert EMAIL.encode() not in exported


# --- AC5: the wrapper only calls methods the installed SDK has -----------------------------------


async def test_wrapper_calls_only_methods_the_sdk_has(logs: _LogRecorder) -> None:
    client = create_autospec(langfuse.Langfuse, instance=True)
    root = create_autospec(LangfuseSpan, instance=True)
    generation = create_autospec(LangfuseGeneration, instance=True)
    tool = create_autospec(LangfuseSpan, instance=True)
    client.start_observation.return_value = root
    root.start_observation.side_effect = [generation, tool, generation]
    prompt = MagicMock()
    prompt.compile.return_value = "versioned prompt"
    client.get_prompt.return_value = prompt
    tracer = Tracer(client)

    events = await _run(_agent(tracer, _tool_then_answer()))
    assert get_prompt_from_langfuse(tracer) == "versioned prompt"
    tracer.flush()
    tracer.shutdown()

    assert [e.type for e in events] == ["tool_call", "tool_result", "text"]
    # A missing method or a wrong signature makes the autospec raise; the wrapper would log it.
    assert logs.named("tracing_error") == []
    for v2_name in ("trace", "generation", "span"):
        assert not hasattr(client, v2_name)
        assert not hasattr(root, v2_name)
    client.start_observation.assert_called_once()
    assert root.start_observation.call_count == 3
    root.end.assert_called_once()
    generation.end.assert_called()
    client.flush.assert_called_once_with()
    client.shutdown.assert_called_once_with()


# --- Tracer / Span behaviour ---------------------------------------------------------------------


def test_traced_marks_an_exception_as_error_and_reraises(real: RealTracer) -> None:
    with pytest.raises(ValueError, match="bad"), real.tracer.traced("failing"):
        raise ValueError("bad")

    attrs = _by_name(real.created_spans(), "failing").attributes
    assert attrs["langfuse.observation.level"] == "ERROR"
    assert "bad" not in repr(dict(attrs))


def test_traced_tags_the_tenant(real: RealTracer) -> None:
    with real.tracer.traced("tenant-span", tenant_id="cell-1"):
        pass

    attrs = _by_name(real.created_spans(), "tenant-span").attributes
    assert attrs["langfuse.observation.metadata.tenant_id"] == '"cell-1"'


def test_traced_root_carries_user_and_metadata(real: RealTracer) -> None:
    with real.tracer.traced("root", user_id="u1", metadata={"tier": "senior"}):
        pass

    attrs = _by_name(real.created_spans(), "root").attributes
    assert attrs["user.id"] == "u1"
    assert attrs["langfuse.observation.metadata.tier"] == '"senior"'


def test_open_span_without_a_tracer_is_a_noop() -> None:
    with open_span(None, "anything", user_id="u") as span:
        span.update(input_data=SSN, output_data=SSN, metadata={"a": 1})
        with span.child("inner", as_type="generation") as inner:
            inner.update(usage_details={"input": 1})
        assert isinstance(span, Span)


def test_open_span_with_a_tracer_records(real: RealTracer) -> None:
    with open_span(real.tracer, "via-helper"):
        pass

    assert [span.name for span in real.created_spans()] == ["via-helper"]


def test_flush_and_shutdown_reach_the_client(real: RealTracer) -> None:
    with (
        patch.object(real.tracer._client, "flush") as flush,
        patch.object(real.tracer._client, "shutdown") as shutdown,
    ):
        real.tracer.flush()
        real.tracer.shutdown()
    flush.assert_called_once_with()
    shutdown.assert_called_once_with()


# --- prompt fetch fails soft ---------------------------------------------------------------------


def test_prompt_is_none_without_a_tracer() -> None:
    assert get_prompt_from_langfuse(None, fallback="x") is None


def test_prompt_loaded_from_langfuse() -> None:
    client = MagicMock()
    client.get_prompt.return_value.compile.return_value = "v7 prompt"

    assert get_prompt_from_langfuse(Tracer(client), name="p", label="staging") == "v7 prompt"
    client.get_prompt.assert_called_once_with(
        "p", label="staging", max_retries=0, fetch_timeout_seconds=2
    )


def test_prompt_timeout_comes_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGFUSE_PROMPT_TIMEOUT_S", "7")
    client = MagicMock()
    client.get_prompt.return_value.compile.return_value = "p"
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    tracer = Tracer(client, prompt_timeout_s=settings.langfuse_prompt_timeout_s)

    tracer.get_prompt("n", label="production")

    assert client.get_prompt.call_args.kwargs["fetch_timeout_seconds"] == 7


def test_prompt_falls_back_when_langfuse_fails(logs: _LogRecorder) -> None:
    client = MagicMock()
    client.get_prompt.side_effect = RuntimeError("down")

    assert get_prompt_from_langfuse(Tracer(client), fallback="local prompt") == "local prompt"
    assert get_prompt_from_langfuse(Tracer(client)) is None
    record = logs.named("langfuse_prompt_fallback")[0]
    assert record["error_type"] == "RuntimeError"
    assert "down" not in repr(record)


# --- AC6: one module imports the SDK -------------------------------------------------------------


def test_langfuse_is_imported_only_in_the_tracing_module() -> None:
    found = subprocess.run(
        ["grep", "-rnE", r"^\s*(import langfuse|from langfuse)", str(SRC_DIR)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.splitlines()

    files = {line.split(":", 1)[0] for line in found}
    assert files == {str(SRC_DIR / "observability" / "tracing.py")}
