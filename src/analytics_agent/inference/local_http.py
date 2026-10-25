"""OpenAI-compatible local loopback HTTP inference client (test-only in this tranche).

Approved rework plan r5+r6+r7.  Security posture (r2 section 8 / r3 A2 /
r4 B1 unchanged):

- numeric loopback origin from trusted config only; ``localhost``/DNS
  names rejected; environment proxies disabled (``ProxyHandler({})``);
  redirects never followed; secret only via a dedicated env var name,
  never echoed in errors or artifacts; metadata always
  ``evidence_eligible=False``; live mode requires an operator-reviewed
  serving manifest that must exactly match trusted config identity fields
  before any send.

Rework hardening (DP-07/DP-08; r6 A2/A3; r7 C3):

- ``DeadlineGuard`` tracks acquired ownership (handler/timer separately);
  cleanup restores only owned state, including the window after handler
  replacement and after a ``setitimer`` failure.  Pre-ownership refusals
  (non-main thread, unsupported platform, foreign handler including
  ``SIG_IGN``, active timer) never touch another process's state.
- The entire call lifecycle — opener creation, payload/Request
  construction, send, header parse, body read — happens inside the
  guarded region, and the HTTP response is closed on success and failure.
- Config and serving manifest are reconstructed and revalidated at the
  adapter boundary (``model_construct``/``model_copy`` bypasses fail
  closed with zero sends).
- ``generate_with_trace`` returns one immutable typed
  :class:`LocalHttpAttempt` whose nested :class:`TransportTrace` carries
  layered observation states (``wire_state``/``wire_bytes_observed``/
  ``content_state``), the derived ``raw_state`` and hashes computed only
  from bytes actually received (the observed count always equals the
  hashed prefix length); ``generate()`` remains the compatible
  single-call wrapper.  No retry/fallback/extra calls.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import signal
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Protocol

from analytics_agent.catalog.canonical import loads_strict
from analytics_agent.dynamic.models import (
    CAPTURE_BYTE_LIMIT,
    RawCallObservation,
    StrictContract,
    TransportTrace,
)
from analytics_agent.inference.base import (
    InferenceReadiness,
    InferenceRequest,
    InferenceResult,
    ProviderMetadata,
)
from pydantic import Field, ValidationError, field_validator, model_validator

_API_KEY_ENV_RE = "^[A-Z][A-Z0-9_]*$"
_MAX_URL_LEN = 512


class LocalHttpTransportError(RuntimeError):
    """Payload-free transport failure; never echoes secrets or bodies."""

    def __init__(self, code: str, detail: str = "", *, phase: str = "unknown") -> None:
        super().__init__(f"{code}{': ' + detail if detail else ''}")
        self.code = code
        self.detail = detail
        self.phase = phase


def _widen_float(value: object) -> float:
    """The single intentional widening: JSON int -> float on trusted config."""

    if type(value) is int or type(value) is float:
        return float(value)  # type: ignore[arg-type]
    raise ValueError("expected int or float, not bool or other type")


class LocalHttpConfig(StrictContract):
    """Trusted transport configuration (all fields mandatory)."""

    host: str = Field(min_length=3, max_length=64)
    port: int = Field(ge=1, le=65535)
    path: str = Field(min_length=1, max_length=128)
    expected_server_alias: str = Field(min_length=1, max_length=128)
    model_artifact: str = Field(min_length=1, max_length=256)
    model_revision: str = Field(min_length=1, max_length=256)
    api_key_env: str = Field(pattern=_API_KEY_ENV_RE)
    socket_timeout_seconds: float = Field(gt=0, le=3600)
    total_deadline_seconds: float = Field(gt=0, le=3600)
    max_response_bytes: int = Field(gt=0, le=64 * 1024 * 1024)
    # Optional typed vLLM chat-template setting; absent preserves the exact
    # previous wire payload (no arbitrary extra-body override exists).
    enable_thinking: bool | None = None

    @field_validator("socket_timeout_seconds", "total_deadline_seconds", mode="before")
    @classmethod
    def widen_numeric(cls, value: object) -> object:
        return _widen_float(value)

    @classmethod
    def create(cls, **kwargs: Any) -> "LocalHttpConfig":
        """Explicit construction entry with the int->float widening."""

        return cls.model_validate(kwargs)

    @property
    def origin(self) -> str:
        host = self.host
        if ":" in host:
            return f"http://[{host}]:{self.port}"
        return f"http://{host}:{self.port}"

    @property
    def url(self) -> str:
        return f"{self.origin}{self.path}"


class ServingManifest(StrictContract):
    """Operator-reviewed serving manifest binding exact identity (r3 A2)."""

    expected_server_alias: str = Field(min_length=1, max_length=128)
    model_artifact: str = Field(min_length=1, max_length=256)
    model_revision: str = Field(min_length=1, max_length=256)
    origin: str = Field(min_length=1, max_length=256)
    runtime: str = Field(min_length=1, max_length=256)
    lifecycle_owner: str = Field(min_length=1, max_length=256)
    resource_owner: str = Field(min_length=1, max_length=256)
    reviewed_by: str = Field(min_length=1, max_length=256)
    reviewed_at: str = Field(min_length=1, max_length=64)

    @classmethod
    def for_config(cls, config: LocalHttpConfig, **kwargs: Any) -> "ServingManifest":
        return cls.model_validate(
            {
                "expected_server_alias": config.expected_server_alias,
                "model_artifact": config.model_artifact,
                "model_revision": config.model_revision,
                "origin": config.origin,
                **kwargs,
            }
        )


def validate_loopback_origin(config: LocalHttpConfig) -> None:
    """Pre-send origin check (r2 section 8.2); before any transmission."""

    origin = config.origin
    if not origin.startswith("http://") or origin.startswith("https://"):
        raise LocalHttpTransportError("ORIGIN_INVALID", "scheme must be http")
    try:
        address = ipaddress.ip_address(config.host)
    except ValueError:
        raise LocalHttpTransportError(
            "ORIGIN_INVALID", "host must be a numeric IP literal"
        ) from None
    if not address.is_loopback:
        raise LocalHttpTransportError("ORIGIN_INVALID", "host is not loopback")
    if config.path != "/v1/chat/completions":
        raise LocalHttpTransportError("ORIGIN_INVALID", "unexpected path")
    if len(config.url) > _MAX_URL_LEN:
        raise LocalHttpTransportError("ORIGIN_INVALID", "url too long")


class DeadlineExceededError(LocalHttpTransportError):
    def __init__(self) -> None:
        super().__init__(
            "DEADLINE_EXCEEDED", "whole-call deadline exceeded", phase="body_read"
        )


class DeadlineGuard:
    """Owned main-thread SIGALRM/ITIMER_REAL absolute deadline (r4 B1/r6 A3).

    Ownership-tracked cleanup: ``_owned_handler``/``_owned_timer`` are set
    immediately as each acquisition succeeds, so an exception in the middle
    of ``install`` (including after handler replacement, and a deadline
    firing during install) restores exactly the owned state and nothing
    else.  Pre-ownership refusals never clear another process's
    timer/handler.
    """

    def __init__(self, deadline_seconds: float) -> None:
        self._deadline = float(deadline_seconds)
        self._prior_handler: Any = None
        self._prior_timer: tuple[float, float] | None = None
        self._owned_handler = False
        self._owned_timer = False

    def _handler(self, signum: int, frame: Any) -> None:  # pragma: no cover
        raise DeadlineExceededError()

    def install(self) -> str | None:
        """Return None when installed, or a payload-free refusal reason."""

        if threading.current_thread() is not threading.main_thread():
            return "DEADLINE_GUARD_UNSUPPORTED"
        if (
            not hasattr(signal, "SIGALRM")
            or not hasattr(signal, "setitimer")
            or not hasattr(signal, "getitimer")
            or not hasattr(signal, "signal")
        ):
            return "DEADLINE_GUARD_UNSUPPORTED"
        prior_handler = signal.getsignal(signal.SIGALRM)
        # Only a default handler with no active timer is installable; a
        # foreign handler (including SIG_IGN) or active timer is a conflict.
        if prior_handler not in (signal.SIG_DFL,):
            return "DEADLINE_GUARD_CONFLICT"
        try:
            prior_timer = signal.getitimer(signal.ITIMER_REAL)
        except (OSError, AttributeError):
            return "DEADLINE_GUARD_UNSUPPORTED"
        if prior_timer != (0.0, 0.0):
            return "DEADLINE_GUARD_CONFLICT"

        self._prior_handler = prior_handler
        self._prior_timer = prior_timer
        # Ownership-tracked acquisition: any failure below restores only
        # what was acquired, never foreign state.
        try:
            signal.signal(signal.SIGALRM, self._handler)
            self._owned_handler = True
        except (OSError, ValueError, TypeError):
            self.close()
            return "DEADLINE_GUARD_UNSUPPORTED"
        # Claim timer ownership *before* the syscall: setitimer is not
        # transactional, so an interrupt or failure can leave an armed
        # timer behind (P-02); close() restores whatever was owned.
        self._owned_timer = True
        try:
            signal.setitimer(signal.ITIMER_REAL, self._deadline)
        except (OSError, ValueError, TypeError):
            self.close()
            return "DEADLINE_GUARD_UNSUPPORTED"
        return None

    def close(self) -> None:
        """Restore only owned state; leave foreign state untouched."""

        if self._owned_timer:
            try:
                signal.setitimer(signal.ITIMER_REAL, 0.0)
            except (OSError, ValueError, TypeError):
                pass
            self._owned_timer = False
        if self._owned_handler:
            try:
                signal.signal(
                    signal.SIGALRM,
                    self._prior_handler
                    if self._prior_handler is not None
                    else signal.SIG_DFL,
                )
            except (OSError, ValueError, TypeError):
                pass
            self._owned_handler = False

    def __enter__(self) -> "DeadlineGuard":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class _RedirectRejector(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


class FakeResponse(Protocol):
    def read(self, size: int = -1) -> bytes: ...


def build_opener() -> urllib.request.OpenerDirector:
    """No proxies from environment, no redirects, no extra handlers."""

    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _RedirectRejector()
    )


class LocalHttpAttempt(StrictContract):
    """One immutable typed attempt with a nested trusted trace (r7 C3).

    ``ok`` is True only for a 2xx, complete-wire, stop-completion,
    alias-matching, strict-JSON-object response.  ``trace`` is the single
    typed transport contract (:class:`TransportTrace`): layered wire/content
    observation states, the derived ``raw_state`` and hashes over exactly
    the bytes observed (``incomplete`` for any observed-prefix termination —
    size abort, timeout, deadline, read failure; ``complete`` at EOF).  A
    prefix hash can never masquerade as a full-response hash, and a parse
    failure never rewrites the observed bytes.
    """

    ok: bool
    result: InferenceResult | None = None
    trace: TransportTrace
    error_code: str | None = None
    phase: str | None = None
    # Named, schema-validated raw evidence: it survives the fixed-schema
    # reconstruction (``model_dump``/``model_validate``) that the planner
    # performs, and is never part of an ordinary outcome/report dump.
    raw_observation: RawCallObservation | None = None

    @model_validator(mode="after")
    def require_success_correlation(self) -> "LocalHttpAttempt":
        """Exact ok/result/error/trace correlation (R2-03).

        The trace alone cannot express success (it has no ``ok`` field), so
        the correlation is enforced here: a successful attempt has a result,
        no error code and an available trace; a failed attempt has no
        result, an error code and a partial/unavailable trace.
        """

        if self.ok:
            if self.result is None:
                raise ValueError("ok attempt requires a result")
            if self.error_code is not None:
                raise ValueError("ok attempt must not carry an error code")
            if self.trace.raw_state != "available":
                raise ValueError("ok attempt requires an available trace")
        else:
            if self.result is not None:
                raise ValueError("failed attempt must not carry a result")
            if self.error_code is None:
                raise ValueError("failed attempt requires an error code")
            if self.trace.raw_state not in ("partial", "unavailable"):
                raise ValueError("failed attempt trace cannot claim availability")
        return self


def _sha256_hex(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _derive_raw_state(
    wire_state: str, content_state: str, *, ok: bool = True
) -> str:
    """Derived overall byte state (r6 A2/r7 C3, ok-aware per R2-05).

    ``available`` requires a *successful* call plus a complete wire and
    extracted content; an observed prefix, unextracted content, or a
    complete+extracted observation whose result validation failed is
    honestly ``partial`` (never ``unavailable``); no observed bytes and no
    content is ``unavailable``.  The parse/result outcome never upgrades or
    erases observed byte completeness.
    """

    if ok and wire_state == "complete" and content_state == "extracted":
        return "available"
    if wire_state in ("unavailable", None) and content_state in (
        "unavailable",
        None,
    ):
        return "unavailable"
    return "partial"


def _bounded_capture(payload: bytes) -> tuple[str, int, bool]:
    """Base64 body, captured byte count and truncation flag for a capture."""

    captured = payload[:CAPTURE_BYTE_LIMIT]
    return (
        base64.b64encode(captured).decode("ascii"),
        len(captured),
        len(captured) < len(payload),
    )


def _raw_observation(
    *,
    wire: bytes = b"",
    content_text: str | None = None,
    wire_sha256: str | None = None,
    content_sha256: str | None = None,
) -> RawCallObservation | None:
    """Bounded raw evidence for one call; ``None`` when nothing was observed.

    Observed/captured counts and truncation flags always disclose the
    capture bound, the hashes are of the original observation, and no field
    is invented when extraction was impossible.
    """

    if not wire and not content_text:
        return None
    wire_b64: str | None = None
    wire_captured = 0
    wire_truncated = False
    if wire:
        wire_b64, wire_captured, wire_truncated = _bounded_capture(wire)
    text_out: str | None = None
    content_observed = 0
    content_captured = 0
    content_truncated = False
    if content_text:
        encoded = content_text.encode("utf-8")
        content_observed = len(encoded)
        text_out = encoded[:CAPTURE_BYTE_LIMIT].decode("utf-8", "ignore")
        content_captured = len(text_out.encode("utf-8"))
        content_truncated = content_captured < content_observed
    return RawCallObservation(
        wire_b64=wire_b64,
        wire_observed_bytes=len(wire),
        wire_captured_bytes=wire_captured,
        wire_capture_truncated=wire_truncated,
        wire_sha256_of_observed=wire_sha256 if wire else None,
        content_text=text_out,
        content_observed_bytes=content_observed,
        content_captured_bytes=content_captured,
        content_capture_truncated=content_truncated,
        content_sha256_of_observed=content_sha256 if content_observed else None,
    )


def _attempt(
    *,
    ok: bool,
    result: InferenceResult | None = None,
    wire_state: str = "unavailable",
    wire_observed: bytes = b"",
    content_state: str = "unavailable",
    content_sha256: str | None = None,
    finish_reason: str | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    error_code: str | None = None,
    phase: str | None = None,
    raw_observation: RawCallObservation | None = None,
) -> LocalHttpAttempt:
    """Build one typed attempt whose trace hashes exactly the observed bytes.

    ``wire_bytes_observed`` is always ``len(wire_observed)``, so the count
    and the recorded prefix hash can never disagree (P-03).
    """

    trace = TransportTrace(
        adapter_kind="local_http",
        raw_wire_sha256=_sha256_hex(wire_observed) if wire_observed else None,
        raw_content_sha256=content_sha256,
        raw_state=_derive_raw_state(wire_state, content_state, ok=ok),
        wire_state=wire_state,
        wire_bytes_observed=len(wire_observed),
        content_state=content_state,
        finish_reason=finish_reason,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        error_code=error_code,
    )
    return LocalHttpAttempt(
        ok=ok,
        result=result,
        trace=trace,
        error_code=error_code,
        phase=phase,
        raw_observation=raw_observation,
    )


def _usage_tokens(body: dict[str, Any], key: str) -> int | None:
    usage = body.get("usage")
    if isinstance(usage, dict):
        value = usage.get(key)
        if type(value) is int:
            return value
    return None


def _observed_usage(value: int | None) -> int | None:
    """Observational token counts: only non-negative integers are recorded."""

    return value if type(value) is int and value >= 0 else None


class LocalHttpInferenceAdapter:
    """One OpenAI-compatible call per request to a pinned loopback origin."""

    def __init__(
        self,
        config: LocalHttpConfig,
        *,
        serving_manifest: ServingManifest | None = None,
        opener_factory: Callable[[], urllib.request.OpenerDirector] | None = None,
        monotonic: Callable[[], float] | None = None,
        open_count: Callable[[int], None] | None = None,
        response_probe: Callable[[Any], None] | None = None,
        test_double: bool = True,
    ) -> None:
        # Injected hooks are test-only: an adapter with any injected opener,
        # clock, counter or probe may never claim live transport.
        if not test_double and any(
            hook is not None
            for hook in (opener_factory, monotonic, open_count, response_probe)
        ):
            raise LocalHttpTransportError(
                "TEST_DOUBLE_INJECTION_CONFLICT", phase="pre_send"
            )
        # Boundary revalidation (DP-07): model_construct/model_copy bypasses
        # with forged or incomplete values fail closed at construction with
        # a payload-free transport error — never a raw Pydantic payload.
        try:
            self._config = LocalHttpConfig.model_validate(
                config.model_dump(mode="python", warnings=False)
            )
        except (ValidationError, AttributeError, TypeError, ValueError):
            raise LocalHttpTransportError("CONFIG_INVALID", phase="pre_send") from None
        if serving_manifest is not None:
            try:
                self._manifest = ServingManifest.model_validate(
                    serving_manifest.model_dump(mode="python", warnings=False)
                )
            except (ValidationError, AttributeError, TypeError, ValueError):
                raise LocalHttpTransportError(
                    "MANIFEST_INVALID", phase="pre_send"
                ) from None
        else:
            self._manifest = None
        self._opener_factory = opener_factory or build_opener
        self._monotonic = monotonic or time.monotonic
        self._open_count = open_count
        self._response_probe = response_probe
        self._metadata = ProviderMetadata(
            provider_id="local-http",
            endpoint=self._config.url,
            model_artifact=self._config.model_artifact,
            model_revision=self._config.model_revision,
            protocol="openai-compatible",
            capability_version="local-http/v1",
            structured_output=False,
            auth_mode="bearer",
            timeout_seconds=float(self._config.socket_timeout_seconds),
            lifecycle_mode="external",
            # Ownership comes from the validated serving manifest when one is
            # present (never hardcoded for live runs); without a manifest the
            # adapter is test-only by construction.
            lifecycle_owner=(
                self._manifest.lifecycle_owner if self._manifest else "project"
            ),
            resource_owner=(
                self._manifest.resource_owner if self._manifest else "project"
            ),
            evidence_eligible=False,
            test_double=bool(test_double or self._manifest is None),
        )

    @property
    def config(self) -> LocalHttpConfig:
        return self._config

    @property
    def metadata(self) -> ProviderMetadata:
        return self._metadata

    @property
    def manifest(self) -> ServingManifest | None:
        """The validated serving manifest, when live mode is configured."""

        return self._manifest

    def readiness(self) -> InferenceReadiness:
        """Side-effect-free readiness: pure config/manifest inspection."""

        try:
            validate_loopback_origin(self._config)
        except LocalHttpTransportError as exc:
            return InferenceReadiness(state="not_ready", detail_code=exc.code)
        if self._manifest is None:
            return InferenceReadiness(
                state="not_ready", detail_code="SERVING_MANIFEST_MISSING"
            )
        mismatch = self._manifest_mismatch_code()
        if mismatch is not None:
            return InferenceReadiness(state="not_ready", detail_code=mismatch)
        return InferenceReadiness(state="ready", detail_code="MANIFEST_AND_CONFIG_OK")

    def _manifest_mismatch_code(self) -> str | None:
        manifest = self._manifest
        config = self._config
        if manifest is None:
            return "SERVING_MANIFEST_MISSING"
        if (
            manifest.expected_server_alias != config.expected_server_alias
            or manifest.model_artifact != config.model_artifact
            or manifest.model_revision != config.model_revision
            or manifest.origin != config.origin
        ):
            return "CONFIG_MANIFEST_MISMATCH"
        return None

    def _build_payload(self, request: InferenceRequest) -> bytes:
        messages = [
            {"role": message.role, "content": message.content}
            for message in request.messages
        ]
        payload = {
            "model": self._config.expected_server_alias,
            "messages": messages,
            "seed": request.seed,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "response_format": {"type": "json_object"},
            "stream": False,
        }
        if self._config.enable_thinking is not None:
            # Only this typed setting may extend the body; there is no
            # caller-supplied override for model/messages/auth.
            payload["chat_template_kwargs"] = {
                "enable_thinking": self._config.enable_thinking
            }
        return json.dumps(payload).encode("utf-8")

    def _note_open(self) -> None:
        if self._open_count is not None:
            self._open_count(1)

    def _pre_send_checks(self, request: InferenceRequest) -> str:
        """All fail-closed pre-send checks; returns the api key or raises."""

        InferenceRequest.model_validate(request)
        validate_loopback_origin(self._config)
        mismatch = self._manifest_mismatch_code()
        if mismatch is not None:
            raise LocalHttpTransportError(mismatch, phase="pre_send")
        api_key = os.environ.get(self._config.api_key_env)
        if api_key is None:
            raise LocalHttpTransportError("AUTH_NOT_CONFIGURED", phase="pre_send")
        return api_key

    def generate_with_trace(self, request: InferenceRequest) -> LocalHttpAttempt:
        """One bounded call returning the immutable typed attempt (r7 C3).

        Every failure is recorded with its phase and the observed
        wire/content state; a failure never triggers a second call.  Guard
        installation runs inside the cleaned-up region, so a deadline
        interrupt or exception during installation still restores the
        exact prior handler/timer (P-02).
        """

        api_key = self._pre_send_checks(request)

        started = self._monotonic()
        guard = DeadlineGuard(self._config.total_deadline_seconds)
        response = None
        chunks: list[bytes] = []
        total = 0
        stage = "send"
        try:
            try:
                refusal = guard.install()
            except DeadlineExceededError:
                raise LocalHttpTransportError(
                    "DEADLINE_EXCEEDED", phase="pre_send"
                ) from None
            except Exception:
                raise LocalHttpTransportError(
                    "TRANSPORT_UNEXPECTED_FAILURE", phase="pre_send"
                ) from None
            if refusal is not None:
                # No ownership was acquired; guard.close() is a no-op for
                # foreign state.  Refusal happens strictly before any send.
                raise LocalHttpTransportError(refusal, phase="pre_send")

            # DP-07: opener creation, payload serialization and Request
            # construction live inside the guarded, cleaned-up region.
            opener = self._opener_factory()
            payload = self._build_payload(request)
            http_request = urllib.request.Request(
                self._config.url,
                data=payload,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                },
            )
            remaining = self._config.total_deadline_seconds - (
                self._monotonic() - started
            )
            socket_timeout = min(
                self._config.socket_timeout_seconds, max(remaining, 0.0)
            )
            self._note_open()
            try:
                response = opener.open(http_request, timeout=socket_timeout)
            except urllib.error.HTTPError as exc:
                # The HTTPError object is itself the file-like error
                # response: hand it to the owned cleanup path before raising
                # (R2-04).  Its body is never read and no redirect is
                # followed; observation state stays unavailable/zero.
                response = exc
                raise LocalHttpTransportError(
                    "HTTP_NON_2XX", f"status {exc.code}", phase="headers"
                ) from None
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", None)
                if isinstance(reason, TimeoutError) or (
                    getattr(reason, "errno", None) == "timed out"
                ):
                    raise LocalHttpTransportError(
                        "SOCKET_TIMEOUT", phase="connect"
                    ) from None
                raise LocalHttpTransportError(
                    "CONNECTION_FAILED", phase="connect"
                ) from None
            except DeadlineExceededError:
                raise
            except TimeoutError:
                raise LocalHttpTransportError("SOCKET_TIMEOUT", phase="connect") from None

            status = getattr(response, "status", None) or response.getcode()
            if status is None:
                raise LocalHttpTransportError(
                    "STATUS_UNAVAILABLE", phase="headers"
                )
            if not 200 <= status < 300:
                raise LocalHttpTransportError(
                    "HTTP_NON_2XX", f"status {status}", phase="headers"
                )

            # Bounded body read with layered observation (P-03): every
            # observed chunk is retained before the size check, so the
            # recorded count always matches the hashed prefix.
            stage = "body_read"
            oversize = False
            while True:
                remaining = self._config.total_deadline_seconds - (
                    self._monotonic() - started
                )
                if remaining <= 0:
                    raise DeadlineExceededError()
                try:
                    chunk = response.read(
                        min(8192, max(self._config.max_response_bytes - total, 1))
                    )
                except DeadlineExceededError:
                    raise
                except TimeoutError:
                    raise LocalHttpTransportError(
                        "SOCKET_TIMEOUT", phase="body_read"
                    ) from None
                except OSError:
                    raise LocalHttpTransportError(
                        "READ_FAILURE", phase="body_read"
                    ) from None
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > self._config.max_response_bytes:
                    oversize = True
                    break

            if oversize:
                raise LocalHttpTransportError(
                    "RESPONSE_OVERSIZE", phase="body_read"
                )
            wire = b"".join(chunks)
            wire_sha = _sha256_hex(wire) if wire else None
            # Bounded observed wire is retained whenever any bytes arrived —
            # including complete responses whose content cannot be extracted
            # (e.g. malformed outer JSON), so diagnosis never loses it.
            wire_only = _raw_observation(wire=wire, wire_sha256=wire_sha)

            # Body parse: strict JSON object.
            try:
                body = loads_strict(wire.decode("utf-8"))
            except Exception:
                return _attempt(
                    ok=False,
                    wire_state="complete",
                    wire_observed=wire,
                    error_code="BODY_PARSE_FAILURE",
                    phase="body_parse",
                    raw_observation=wire_only,
                )
            if not isinstance(body, dict):
                return _attempt(
                    ok=False,
                    wire_state="complete",
                    wire_observed=wire,
                    error_code="BODY_NOT_OBJECT",
                    phase="body_parse",
                    raw_observation=wire_only,
                )

            model_alias = body.get("model")
            if model_alias != self._config.expected_server_alias:
                return _attempt(
                    ok=False,
                    wire_state="complete",
                    wire_observed=wire,
                    error_code="MODEL_ALIAS_MISMATCH",
                    phase="identity",
                    raw_observation=wire_only,
                )
            choices = body.get("choices")
            if not isinstance(choices, list) or not choices:
                return _attempt(
                    ok=False,
                    wire_state="complete",
                    wire_observed=wire,
                    error_code="CHOICES_INVALID",
                    phase="body_parse",
                    raw_observation=wire_only,
                )
            choice = choices[0]
            if not isinstance(choice, dict):
                return _attempt(
                    ok=False,
                    wire_state="complete",
                    wire_observed=wire,
                    error_code="CHOICES_INVALID",
                    phase="body_parse",
                    raw_observation=wire_only,
                )
            message = choice.get("message")
            if not isinstance(message, dict):
                return _attempt(
                    ok=False,
                    wire_state="complete",
                    wire_observed=wire,
                    error_code="MESSAGE_INVALID",
                    phase="body_parse",
                    raw_observation=wire_only,
                )

            # Observation fields come from the parsed body, never guessed.
            # The content is extracted BEFORE the completion gate so a length
            # (or otherwise non-stop) completion keeps its original output.
            finish_raw = choice.get("finish_reason")
            finish_reason = (
                finish_raw
                if isinstance(finish_raw, str) and 1 <= len(finish_raw) <= 64
                else None
            )
            raw_prompt_tokens = _usage_tokens(body, "prompt_tokens")
            raw_completion_tokens = _usage_tokens(body, "completion_tokens")
            # Observation records only valid, non-negative counts; the raw
            # values still go through InferenceResult validation unchanged.
            prompt_tokens = _observed_usage(raw_prompt_tokens)
            completion_tokens = _observed_usage(raw_completion_tokens)
            content_text = message.get("content")
            if not isinstance(content_text, str):
                return _attempt(
                    ok=False,
                    wire_state="complete",
                    wire_observed=wire,
                    content_state="not_string",
                    finish_reason=finish_reason,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    error_code="CONTENT_NOT_STRING",
                    phase="content_parse",
                    raw_observation=wire_only,
                )
            content_sha = _sha256_hex(content_text.encode("utf-8"))
            content_raw = _raw_observation(
                wire=wire,
                content_text=content_text,
                wire_sha256=wire_sha,
                content_sha256=content_sha,
            )
            if finish_raw != "stop":
                # Categorical and honest: the literal reason is retained and
                # an unknown reason is never relabelled as length.
                return _attempt(
                    ok=False,
                    wire_state="complete",
                    wire_observed=wire,
                    content_state="extracted",
                    content_sha256=content_sha,
                    finish_reason=finish_reason,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    error_code="COMPLETION_NOT_STOPPED",
                    phase="completion",
                    raw_observation=content_raw,
                )
            content_text = message.get("content")
            if not isinstance(content_text, str):
                return _attempt(
                    ok=False,
                    wire_state="complete",
                    wire_observed=wire,
                    content_state="not_string",
                    error_code="CONTENT_NOT_STRING",
                    phase="content_parse",
                )

            # Content fully extracted (hash computed above); the JSON parse is
            # a separate dimension and never rewrites the observed bytes.
            try:
                parsed = loads_strict(content_text)
            except Exception:
                return _attempt(
                    ok=False,
                    wire_state="complete",
                    wire_observed=wire,
                    content_state="parse_failed",
                    content_sha256=content_sha,
                    finish_reason=finish_reason,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    error_code="CONTENT_PARSE_FAILURE",
                    phase="content_parse",
                    raw_observation=content_raw,
                )
            if not isinstance(parsed, dict):
                return _attempt(
                    ok=False,
                    wire_state="complete",
                    wire_observed=wire,
                    content_state="parse_failed",
                    content_sha256=content_sha,
                    finish_reason=finish_reason,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    error_code="CONTENT_NOT_OBJECT",
                    phase="content_parse",
                    raw_observation=content_raw,
                )

            try:
                result = InferenceResult(
                    content=parsed,
                    provider=self._metadata,
                    latency_ms=max(
                        0, int((self._monotonic() - started) * 1000)
                    ),
                    prompt_tokens=raw_prompt_tokens,
                    completion_tokens=raw_completion_tokens,
                )
            except Exception:
                # R2-05: the wire and content were fully observed; only the
                # result metadata failed validation.  Preserve the complete
                # wire/count/hash, the extracted content and its hash as an
                # observed partial state — never rewrite them as unavailable
                # or relabel the phase as a read failure.
                return _attempt(
                    ok=False,
                    wire_state="complete",
                    wire_observed=wire,
                    content_state="extracted",
                    content_sha256=content_sha,
                    finish_reason=finish_reason,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    error_code="RESULT_INVALID",
                    phase="result_validation",
                    raw_observation=content_raw,
                )

            return _attempt(
                ok=True,
                result=result,
                wire_state="complete",
                wire_observed=wire,
                content_state="extracted",
                content_sha256=content_sha,
                finish_reason=finish_reason,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                raw_observation=content_raw,
            )
        except LocalHttpTransportError as exc:
            prefix = b"".join(chunks)
            return _attempt(
                ok=False,
                wire_state="incomplete" if prefix else "unavailable",
                wire_observed=prefix,
                error_code=exc.code,
                phase=exc.phase,
                raw_observation=_raw_observation(
                    wire=prefix,
                    wire_sha256=_sha256_hex(prefix) if prefix else None,
                ),
            )
        except DeadlineExceededError:
            prefix = b"".join(chunks)
            return _attempt(
                ok=False,
                wire_state="incomplete" if prefix else "unavailable",
                wire_observed=prefix,
                error_code="DEADLINE_EXCEEDED",
                phase=stage,
                raw_observation=_raw_observation(
                    wire=prefix,
                    wire_sha256=_sha256_hex(prefix) if prefix else None,
                ),
            )
        except Exception:
            # Unexpected opener/setup/read failures (DP-05/r6 A3): the
            # finally below still restores owned signal state; any bytes
            # already observed are preserved as an incomplete prefix
            # (P-03) instead of being reported as no observation.
            prefix = b"".join(chunks)
            return _attempt(
                ok=False,
                wire_state="incomplete" if prefix else "unavailable",
                wire_observed=prefix,
                error_code="TRANSPORT_UNEXPECTED_FAILURE",
                phase=stage,
                raw_observation=_raw_observation(
                    wire=prefix,
                    wire_sha256=_sha256_hex(prefix) if prefix else None,
                ),
            )
        finally:
            # Response close on success and failure (DP-07); neither the
            # response close nor the test probe callback may skip guard
            # cleanup (P-02).  Guard cleanup covers the entire lifecycle
            # including installation, opener creation and payload build.
            try:
                if response is not None:
                    close = getattr(response, "close", None)
                    if callable(close):
                        close()
            except Exception:
                pass
            try:
                if self._response_probe is not None:
                    self._response_probe(response)
            except Exception:
                pass
            guard.close()

    def generate(self, request: InferenceRequest) -> InferenceResult:
        """Compatible single-call wrapper over ``generate_with_trace``.

        Raises :class:`LocalHttpTransportError` fail-closed on any failure;
        the typed attempt (with layered observation states) is available via
        ``generate_with_trace``.  No extra calls on either route.
        """

        attempt = self.generate_with_trace(request)
        if attempt.ok:
            return attempt.result  # type: ignore[return-value]
        raise LocalHttpTransportError(
            attempt.error_code or "TRANSPORT_FAILED",
            phase=attempt.phase or "unknown",
        )


__all__ = [
    "DeadlineExceededError",
    "DeadlineGuard",
    "FakeResponse",
    "LocalHttpAttempt",
    "LocalHttpConfig",
    "LocalHttpInferenceAdapter",
    "LocalHttpTransportError",
    "ServingManifest",
    "build_opener",
    "validate_loopback_origin",
]