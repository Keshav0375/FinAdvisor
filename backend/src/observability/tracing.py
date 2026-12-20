"""The one place the Langfuse SDK (5.x) is used.

Tracing never fails a request: every SDK call goes through `_guard`, which logs `tracing_error`
(operation and exception type only, never a payload) and swallows the error. Without Langfuse
keys, `init_tracing` returns None and callers use `open_span`, which then does nothing.

Sensitive spans (the default) drop their input and output before the SDK sees them, so nothing is
captured on the span. Non-sensitive spans still pass through `SpanMasker`, the `mask_otel_spans`
hook, which scrubs the text with the regex PII redactor just before export.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from types import TracebackType
from typing import Any, Literal

import langfuse
import structlog
from langfuse.types import MaskOtelSpansParams, MaskOtelSpansResult, OtelSpanPatch

from src.config import Settings
from src.pii.fallback import RegexRedactor

log = structlog.get_logger()

REDACTED = "[REDACTED]"

# Attributes that carry user or model text. Everything else (model name, usage, type, level) is
# structural and left alone: the regex redactor would corrupt it (a model id contains digits that
# look like an account number).
CONTENT_KEY_PREFIXES = (
    "langfuse.observation.input",
    "langfuse.observation.output",
    "langfuse.observation.metadata",
    "langfuse.observation.status_message",
    "langfuse.trace.metadata",
    "gen_ai.prompt",
    "gen_ai.completion",
)

ObservationType = Literal["span", "generation"]


def _guard(op: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any | None:
    """Call into the SDK; on any error log `tracing_error` (no payload) and return None."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        log.warning("tracing_error", op=op, error_type=type(exc).__name__)
        return None


def _is_content_key(key: str) -> bool:
    return key.startswith(CONTENT_KEY_PREFIXES)


class SpanMasker:
    """`mask_otel_spans` hook. It runs on the exporter thread once per batch, and a hook that raises
    makes the SDK drop the whole batch, so it never raises: a value it cannot redact becomes
    `[REDACTED]`, a failure of the hook itself deletes all content attributes of the batch."""

    def __init__(self, redactor: RegexRedactor) -> None:
        self._redactor = redactor
        self._failure_logged = False

    def __call__(self, *, params: MaskOtelSpansParams) -> MaskOtelSpansResult:
        try:
            patches: dict[Any, OtelSpanPatch | None] = {}
            for identifier, span in params.spans.items():
                patch = self._patch_for(span.attributes)
                if patch is not None:
                    patches[identifier] = patch
            return MaskOtelSpansResult(span_patches=patches)
        except Exception as exc:
            self._log_failure(exc)
            return self._delete_all_content(params)

    def _patch_for(self, attributes: Mapping[str, Any]) -> OtelSpanPatch | None:
        updates: dict[str, Any] = {}
        for key, value in attributes.items():
            if not _is_content_key(key):
                continue
            masked = self._mask_value(value)
            if masked != value:
                updates[key] = masked
        return OtelSpanPatch(set_attributes=updates) if updates else None

    def _mask_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._redact(value)
        if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
            return [self._redact(item) for item in value]
        return value

    def _redact(self, text: str) -> str:
        try:
            return self._redactor.redact(text).redacted_text
        except Exception as exc:
            self._log_failure(exc)
            return REDACTED

    def _delete_all_content(self, params: MaskOtelSpansParams) -> MaskOtelSpansResult:
        try:
            patches: dict[Any, OtelSpanPatch | None] = {}
            for identifier, span in params.spans.items():
                keys = tuple(key for key in span.attributes if _is_content_key(key))
                if keys:
                    patches[identifier] = OtelSpanPatch(delete_attributes=keys)
            return MaskOtelSpansResult(span_patches=patches)
        except Exception:
            return MaskOtelSpansResult()

    def _log_failure(self, exc: Exception) -> None:
        if self._failure_logged:
            return
        self._failure_logged = True
        log.warning("tracing_error", op="mask", error_type=type(exc).__name__)


class Span:
    """A started observation. Use it as a context manager so it always ends.

    Sensitive spans silently drop `input_data` and `output_data`. All methods are no-ops on a span
    whose creation failed or that comes from `open_span(None, ...)`.
    """

    def __init__(self, observation: Any | None, *, sensitive: bool) -> None:
        self._observation = observation
        self._sensitive = sensitive
        self._ended = False

    @classmethod
    def noop(cls) -> Span:
        return cls(None, sensitive=True)

    def update(
        self,
        *,
        input_data: Any = None,
        output_data: Any = None,
        metadata: Mapping[str, Any] | None = None,
        usage_details: Mapping[str, int] | None = None,
        level: Literal["DEBUG", "DEFAULT", "WARNING", "ERROR"] | None = None,
    ) -> None:
        if self._observation is None:
            return
        fields: dict[str, Any] = {}
        if not self._sensitive:
            fields.update(input=input_data, output=output_data)
        if metadata is not None:
            fields["metadata"] = dict(metadata)
        if usage_details is not None:
            fields["usage_details"] = dict(usage_details)
        if level is not None:
            fields["level"] = level
        fields = {key: value for key, value in fields.items() if value is not None}
        if fields:
            _guard("update", self._observation.update, **fields)

    def child(
        self,
        name: str,
        *,
        as_type: ObservationType = "span",
        sensitive: bool = True,
        model: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> Span:
        if self._observation is None:
            return Span.noop()
        kwargs = _observation_kwargs(name, as_type=as_type, model=model, metadata=metadata)
        observation = _guard("child", self._observation.start_observation, **kwargs)
        return Span(observation, sensitive=sensitive) if observation is not None else Span.noop()

    def end(self) -> None:
        if self._observation is None or self._ended:
            return
        self._ended = True
        _guard("end", self._observation.end)

    def __enter__(self) -> Span:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc is not None and isinstance(exc, Exception):
            self.update(level="ERROR")
        self.end()


def _observation_kwargs(
    name: str,
    *,
    as_type: ObservationType,
    model: str | None,
    metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"name": name, "as_type": as_type}
    if model is not None:
        kwargs["model"] = model
    if metadata:
        kwargs["metadata"] = dict(metadata)
    return kwargs


def user_hash(user_id: str) -> str:
    """Stable short hash of a user id, so no raw id leaves the app (arch 09 `user_hash`)."""
    return hashlib.sha256(user_id.encode()).hexdigest()[:16]


class Tracer:
    """Facade over one Langfuse client. Build it with `init_tracing`."""

    def __init__(self, client: Any, *, prompt_timeout_s: int = 2) -> None:
        self._client = client
        self._prompt_timeout_s = prompt_timeout_s

    def traced(
        self,
        name: str,
        *,
        sensitive: bool = True,
        tenant_id: str | None = None,
        as_type: ObservationType = "span",
        user_id: str | None = None,
        model: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> Span:
        """Start a root observation (a trace). Use `Span.child` for nested ones."""
        merged = dict(metadata or {})
        if tenant_id is not None:
            merged["tenant_id"] = tenant_id
        kwargs = _observation_kwargs(name, as_type=as_type, model=model, metadata=merged)
        observation = _guard("start", self._start_root, user_id, kwargs)
        return Span(observation, sensitive=sensitive) if observation is not None else Span.noop()

    def _start_root(self, user_id: str | None, kwargs: dict[str, Any]) -> Any:
        # The context is entered and left inside this call, so nothing leaks across the yields of
        # an async generator; the SDK's span processor copies user_id onto the new span.
        scope = langfuse.propagate_attributes(user_id=user_id) if user_id else nullcontext()
        with scope:
            return self._client.start_observation(**kwargs)

    def get_prompt(self, name: str, *, label: str) -> str:
        """Fetch and compile a managed prompt. Raises on failure: callers handle it."""
        # No retries and a short timeout: a down Langfuse must cost one quick miss, not 3 x 5 s.
        prompt = self._client.get_prompt(
            name, label=label, max_retries=0, fetch_timeout_seconds=self._prompt_timeout_s
        )
        compiled: str = prompt.compile()
        return compiled

    def flush(self) -> None:
        _guard("flush", lambda: self._client.flush())

    def shutdown(self) -> None:
        _guard("shutdown", lambda: self._client.shutdown())


def open_span(
    tracer: Tracer | None,
    name: str,
    *,
    sensitive: bool = True,
    tenant_id: str | None = None,
    as_type: ObservationType = "span",
    user_id: str | None = None,
    model: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> Span:
    """`tracer.traced(...)`, or a no-op span when tracing is off."""
    if tracer is None:
        return Span.noop()
    return tracer.traced(
        name,
        sensitive=sensitive,
        tenant_id=tenant_id,
        as_type=as_type,
        user_id=user_id,
        model=model,
        metadata=metadata,
    )


def init_tracing(settings: Settings, *, tracer_provider: Any = None) -> Tracer | None:
    """Build the tracer, or None (no client, no network) when Langfuse is off or has no keys.

    `tracer_provider` is the SDK's own injection point for a private OpenTelemetry provider; the
    app leaves it unset and the SDK uses the process-wide one.
    """
    if not settings.langfuse_enabled:
        log.info("langfuse_skipped", reason="LANGFUSE_ENABLED is false")
        return None
    secret = settings.langfuse_secret_key
    if not (settings.langfuse_host and settings.langfuse_public_key and secret):
        log.info("langfuse_skipped", reason="Langfuse host or keys missing")
        return None
    client = _guard(
        "init",
        langfuse.Langfuse,
        public_key=settings.langfuse_public_key,
        secret_key=secret.get_secret_value(),
        base_url=settings.langfuse_host,
        mask_otel_spans=SpanMasker(RegexRedactor()),
        tracer_provider=tracer_provider,
    )
    if client is None:
        return None
    log.info("langfuse_initialized", host=settings.langfuse_host)
    return Tracer(client, prompt_timeout_s=settings.langfuse_prompt_timeout_s)


def get_prompt_from_langfuse(
    tracer: Tracer | None,
    *,
    name: str = "finadvisor-system",
    label: str = "production",
    fallback: str = "",
) -> str | None:
    if tracer is None:
        return None
    try:
        compiled = tracer.get_prompt(name, label=label)
        log.info("langfuse_prompt_loaded", name=name, label=label)
        return compiled
    except Exception as exc:
        log.warning("langfuse_prompt_fallback", name=name, error_type=type(exc).__name__)
        return fallback if fallback else None
