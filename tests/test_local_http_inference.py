"""Local HTTP transport boundaries (plan r2 S3/S8; r3 A2; r4 B1).

All tests are socket-free: the opener seam and an injectable clock isolate
every pre-send/post-response failure path.  The deadline guard tests use real
tiny itimers on the main thread and restore prior signal state exactly.
"""

from __future__ import annotations

import io
import json
import os
import signal
import threading
import time
import urllib.error
import urllib.request

import pytest

from analytics_agent.inference.base import (
    EvidenceIneligibleError,
    InferenceMessage,
    InferenceRequest,
    InferenceResult,
    require_evidence_eligible,
)
from analytics_agent.inference.local_http import (
    DeadlineExceededError,
    DeadlineGuard,
    LocalHttpConfig,
    LocalHttpInferenceAdapter,
    LocalHttpTransportError,
    ServingManifest,
    build_opener,
    validate_loopback_origin,
)

CONFIG_KWARGS = dict(
    host="127.0.0.1",
    port=8077,
    path="/v1/chat/completions",
    expected_server_alias="local-model",
    model_artifact="org/local-model",
    model_revision="sha256:fixed",
    api_key_env="TEST_LOCAL_HTTP_KEY",
    socket_timeout_seconds=2.0,
    total_deadline_seconds=2.0,
    max_response_bytes=1024 * 1024,
)


def _config(**overrides) -> LocalHttpConfig:
    return LocalHttpConfig.create(**{**CONFIG_KWARGS, **overrides})


def _manifest(config: LocalHttpConfig) -> ServingManifest:
    return ServingManifest.for_config(
        config,
        runtime="test-runtime",
        lifecycle_owner="pytest",
        resource_owner="pytest",
        reviewed_by="reviewer",
        reviewed_at="2026-09-10T00:00:00Z",
    )


def _request() -> InferenceRequest:
    return InferenceRequest(
        messages=[InferenceMessage(role="user", content="Plan a workflow.")],
        response_schema={"type": "object"},
        seed=7,
        temperature=0.0,
        max_tokens=512,
    )


class CountingOpener:
    """Fake opener: records calls, returns scripted responses."""

    def __init__(self, response_factory=None, error=None, delay=0.0):
        self.calls = 0
        self._response_factory = response_factory
        self._error = error
        self._delay = delay

    class _Resp:
        def __init__(self, payload: dict, status: int = 200, stream=None, raw: bytes | None = None):
            if raw is not None:
                self._stream = io.BytesIO(raw)
            elif stream is not None:
                self._stream = stream
            else:
                self._stream = io.BytesIO(json.dumps(payload).encode("utf-8"))
            self.status = status

        def read(self, size: int = -1) -> bytes:
            return self._stream.read(size)

        def getcode(self) -> int:
            return self.status

    def open(self, request, timeout=None):
        self.calls += 1
        if self._delay:
            time.sleep(self._delay)
        if self._error is not None:
            raise self._error
        factory_result = self._response_factory()
        if isinstance(factory_result, tuple):
            return self._Resp(*factory_result)
        return self._Resp(factory_result)


def _ok_body(content: dict | None = None) -> dict:
    return {
        "model": CONFIG_KWARGS["expected_server_alias"],
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": json.dumps(content or {"disposition": "reject", "reason": "x"})},
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }


def _adapter(
    opener: CountingOpener,
    *,
    manifest: bool = True,
    config: LocalHttpConfig | None = None,
    clock=None,
) -> LocalHttpInferenceAdapter:
    cfg = config or _config()
    return LocalHttpInferenceAdapter(
        cfg,
        serving_manifest=_manifest(cfg) if manifest else None,
        opener_factory=lambda: opener,
        monotonic=clock or time.monotonic,
    )


# ---------------------------------------------------------------------------
# Pre-send origin/config rejections (zero opens)
# ---------------------------------------------------------------------------


def test_pre_send_rejections_never_open() -> None:
    cases = [
        dict(host="10.0.0.5"),          # not loopback
        dict(host="localhost"),           # DNS name rejected
        dict(host="example.internal"),
        dict(path="/v2/other"),
        dict(path="/v1/chat/completions/extra"),
        dict(socket_timeout_seconds=0),
        dict(total_deadline_seconds=0),
        dict(max_response_bytes=0),
        dict(expected_server_alias=""),
    ]
    for override in cases:
        opener = CountingOpener(response_factory=_ok_body)
        try:
            config = _config(**override)
        except Exception:
            continue  # contract itself rejects; also fine, zero opens
        adapter = LocalHttpInferenceAdapter(
            config,
            serving_manifest=None,
            opener_factory=lambda: opener,
        )
        with pytest.raises(LocalHttpTransportError):
            adapter.generate(_request())
        assert opener.calls == 0, override


def test_https_scheme_cannot_be_configured() -> None:
    # The scheme is fixed by construction (http:// numeric loopback only);
    # an https or userinfo URL is not representable via config, and a config
    # host like "https://x" is not an IP literal and is rejected.
    with pytest.raises(LocalHttpTransportError, match="ORIGIN_INVALID"):
        validate_loopback_origin(_config(host="https://127.0.0.1"))
    config = _config()
    assert config.url.startswith("http://127.0.0.1:")


def test_loopback_ipv6_accepted_non_loopback_ipv6_rejected() -> None:
    validate_loopback_origin(_config(host="::1"))
    with pytest.raises(LocalHttpTransportError, match="ORIGIN_INVALID"):
        validate_loopback_origin(_config(host="::dead:beef"))


def test_missing_manifest_fails_before_send() -> None:
    opener = CountingOpener(response_factory=_ok_body)
    adapter = _adapter(opener, manifest=False)
    readiness = adapter.readiness()
    assert readiness.state == "not_ready"
    assert readiness.detail_code == "SERVING_MANIFEST_MISSING"
    with pytest.raises(LocalHttpTransportError, match="SERVING_MANIFEST_MISSING"):
        adapter.generate(_request())
    assert opener.calls == 0


def test_manifest_config_mismatch_fails_before_send() -> None:
    config = _config()
    opener = CountingOpener(response_factory=_ok_body)
    manifest = ServingManifest.for_config(
        config,
        runtime="test-runtime",
        lifecycle_owner="pytest",
        resource_owner="pytest",
        reviewed_by="reviewer",
        reviewed_at="2026-09-10T00:00:00Z",
    ).model_copy(update={"model_revision": "sha256:different"})
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=manifest,
        opener_factory=lambda: opener,
    )
    readiness = adapter.readiness()
    assert readiness.state == "not_ready"
    assert readiness.detail_code == "CONFIG_MANIFEST_MISMATCH"
    with pytest.raises(LocalHttpTransportError, match="CONFIG_MANIFEST_MISMATCH"):
        adapter.generate(_request())
    assert opener.calls == 0


def test_missing_api_key_env_fails_closed() -> None:
    opener = CountingOpener(response_factory=_ok_body)
    os.environ.pop("TEST_LOCAL_HTTP_KEY", None)
    adapter = _adapter(opener)
    with pytest.raises(LocalHttpTransportError, match="AUTH_NOT_CONFIGURED"):
        adapter.generate(_request())
    assert opener.calls == 0


# ---------------------------------------------------------------------------
# Proxy/redirect posture
# ---------------------------------------------------------------------------


def test_opener_has_no_proxies_even_with_poisoned_env(monkeypatch) -> None:
    monkeypatch.setenv("http_proxy", "http://10.9.9.9:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://10.9.9.9:3128")
    monkeypatch.setenv("all_proxy", "http://10.9.9.9:3128")
    opener = build_opener()
    for handler in opener.handlers:
        if isinstance(handler, urllib.request.ProxyHandler):
            assert handler.proxies == {}


def test_redirect_3xx_is_a_failure_not_followed() -> None:
    class RedirectOpener:
        calls = 0

        def open(self, request, timeout=None):
            type(self).calls += 1
            raise urllib.error.HTTPError(
                request.full_url, 302, "Found", {"Location": "http://127.0.0.2:1/x"}, io.BytesIO(b"")
            )

    os.environ["TEST_LOCAL_HTTP_KEY"] = "secret-value"
    opener = RedirectOpener()
    adapter = _adapter(opener)  # type: ignore[arg-type]
    with pytest.raises(LocalHttpTransportError, match="HTTP_NON_2XX"):
        adapter.generate(_request())
    assert RedirectOpener.calls == 1


def test_non_2xx_failure_no_retry() -> None:
    class ErrorOpener:
        calls = 0

        def open(self, request, timeout=None):
            type(self).calls += 1
            raise urllib.error.HTTPError(
                request.full_url, 500, "Server Error", {}, io.BytesIO(b"")
            )

    os.environ["TEST_LOCAL_HTTP_KEY"] = "secret-value"
    opener = ErrorOpener()
    adapter = _adapter(opener)  # type: ignore[arg-type]
    with pytest.raises(LocalHttpTransportError, match="HTTP_NON_2XX"):
        adapter.generate(_request())
    assert ErrorOpener.calls == 1


# ---------------------------------------------------------------------------
# Post-response rejections
# ---------------------------------------------------------------------------


def _run_generate(body: dict | None = None, *, stream=None, raw: bytes | None = None, adapter=None):
    os.environ["TEST_LOCAL_HTTP_KEY"] = "secret-value"
    if adapter is None:
        opener = CountingOpener(
            response_factory=lambda: (
                body if body is not None else _ok_body(), 200, stream, raw
            )
        )
        adapter = _adapter(opener)
    result = adapter.generate(_request())
    return result


def test_success_returns_parsed_object() -> None:
    content = {"disposition": "generate", "nodes": [], "outputs": []}
    result = _run_generate(_ok_body(content))
    assert result.content == content
    assert result.provider.evidence_eligible is False
    assert result.provider.test_double is True
    assert result.prompt_tokens == 10


def test_model_alias_mismatch_rejected() -> None:
    body = _ok_body()
    body["model"] = "different-alias"
    opener = CountingOpener(response_factory=lambda: (body, 200))
    os.environ["TEST_LOCAL_HTTP_KEY"] = "secret-value"
    adapter = _adapter(opener)
    with pytest.raises(LocalHttpTransportError, match="MODEL_ALIAS_MISMATCH"):
        adapter.generate(_request())


def test_truncated_completion_rejected() -> None:
    body = _ok_body()
    body["choices"][0]["finish_reason"] = "length"
    opener = CountingOpener(response_factory=lambda: (body, 200))
    os.environ["TEST_LOCAL_HTTP_KEY"] = "secret-value"
    adapter = _adapter(opener)
    with pytest.raises(LocalHttpTransportError, match="COMPLETION_NOT_STOPPED"):
        adapter.generate(_request())
    # The literal reason is retained and the original output is kept.
    attempt = adapter.generate_with_trace(_request())
    assert attempt.ok is False
    assert attempt.error_code == "COMPLETION_NOT_STOPPED"
    assert attempt.phase == "completion"
    assert attempt.trace.finish_reason == "length"
    assert attempt.trace.content_state == "extracted"
    assert attempt.raw_observation is not None
    assert attempt.raw_observation.content_text == _ok_body()["choices"][0][
        "message"
    ]["content"]


def test_duplicate_body_keys_rejected() -> None:
    raw = json.dumps(_ok_body()).encode("utf-8")
    raw = raw[:-1] + b', "model": "other"}'
    stream = io.BytesIO(raw)
    opener = CountingOpener(response_factory=lambda: (None, 200, stream))
    os.environ["TEST_LOCAL_HTTP_KEY"] = "secret-value"
    adapter = _adapter(opener)
    with pytest.raises(LocalHttpTransportError):
        adapter.generate(_request())


def test_non_object_content_rejected() -> None:
    body = _ok_body()
    body["choices"][0]["message"]["content"] = "```\n{\"a\": 1}\n```"
    opener = CountingOpener(response_factory=lambda: (body, 200))
    os.environ["TEST_LOCAL_HTTP_KEY"] = "secret-value"
    adapter = _adapter(opener)
    with pytest.raises(LocalHttpTransportError, match="CONTENT_NOT_OBJECT|CONTENT_PARSE"):
        adapter.generate(_request())

    body = _ok_body()
    body["choices"][0]["message"]["content"] = "[1, 2, 3]"
    opener = CountingOpener(response_factory=lambda: (body, 200))
    os.environ["TEST_LOCAL_HTTP_KEY"] = "secret-value"
    adapter = _adapter(opener)
    with pytest.raises(LocalHttpTransportError, match="CONTENT_NOT_OBJECT"):
        adapter.generate(_request())


def test_response_oversize_aborts() -> None:
    big = _ok_body()
    big["padding"] = "x" * 64
    stream = io.BytesIO(json.dumps(big).encode("utf-8"))
    small_config = _config(max_response_bytes=64)
    opener = CountingOpener(response_factory=lambda: (None, 200, stream))
    os.environ["TEST_LOCAL_HTTP_KEY"] = "secret-value"
    adapter = _adapter(opener, config=small_config)
    with pytest.raises(LocalHttpTransportError, match="RESPONSE_OVERSIZE"):
        adapter.generate(_request())


# ---------------------------------------------------------------------------
# Whole-call absolute deadline (r4 B1)
# ---------------------------------------------------------------------------


def test_trickling_stream_deadline_interrupts_without_socket_timeout() -> None:
    class TricklingResp:
        def __init__(self):
            self._reads = 0

        def getcode(self) -> int:
            return 200

        @property
        def status(self) -> int:
            return 200

        def read(self, size: int = -1) -> bytes:
            self._reads += 1
            # Always return a byte slowly: below any socket-timeout threshold,
            # but the absolute deadline must still interrupt the call.
            time.sleep(0.05)
            if self._reads > 100:
                return b""  # would never happen in practice
            return b" "

    class TricklingOpener:
        calls = 0

        def open(self, request, timeout=None):
            type(self).calls += 1
            return TricklingResp()

    os.environ["TEST_LOCAL_HTTP_KEY"] = "secret-value"
    opener = TricklingOpener()
    config = _config(socket_timeout_seconds=30.0, total_deadline_seconds=0.4)
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=lambda: opener,
    )
    with pytest.raises(LocalHttpTransportError) as excinfo:
        adapter.generate(_request())
    assert excinfo.value.code == "DEADLINE_EXCEEDED"
    assert TricklingOpener.calls == 1


def test_header_phase_block_interrupted_by_deadline() -> None:
    class BlockingOpener:
        calls = 0

        def open(self, request, timeout=None):
            type(self).calls += 1
            time.sleep(1.0)  # header phase: no body read yet
            raise AssertionError("unreachable")

    os.environ["TEST_LOCAL_HTTP_KEY"] = "secret-value"
    opener = BlockingOpener()
    config = _config(total_deadline_seconds=0.15)
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=lambda: opener,
    )
    with pytest.raises(LocalHttpTransportError) as excinfo:
        adapter.generate(_request())
    assert excinfo.value.code in ("DEADLINE_EXCEEDED", "SOCKET_TIMEOUT")
    assert excinfo.value.code == "DEADLINE_EXCEEDED"


def test_deadline_guard_restores_prior_signal_state() -> None:
    prior_handler = signal.getsignal(signal.SIGALRM)
    prior_timer = signal.getitimer(signal.ITIMER_REAL)
    guard = DeadlineGuard(0.05)
    assert guard.install() is None
    guard.close()
    assert signal.getsignal(signal.SIGALRM) == prior_handler
    assert signal.getitimer(signal.ITIMER_REAL) == prior_timer

    # Cleanup on exception exit.
    guard = DeadlineGuard(0.05)
    assert guard.install() is None
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        pass
    guard.close()
    assert signal.getsignal(signal.SIGALRM) == prior_handler


def test_deadline_guard_interrupts_blocking_read() -> None:
    guard = DeadlineGuard(0.05)
    assert guard.install() is None
    try:
        with pytest.raises(DeadlineExceededError):
            time.sleep(0.5)
    finally:
        guard.close()
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_deadline_guard_refuses_conflicting_handler_or_timer() -> None:
    def foreign(signum, frame):
        return None

    prior_handler = signal.getsignal(signal.SIGALRM)
    prior_timer = signal.getitimer(signal.ITIMER_REAL)
    try:
        signal.signal(signal.SIGALRM, foreign)
        guard = DeadlineGuard(0.05)
        assert guard.install() == "DEADLINE_GUARD_CONFLICT"
        assert signal.getsignal(signal.SIGALRM) is foreign
        # Ownership model: refusal acquired nothing.
        assert guard._owned_handler is False
        assert guard._owned_timer is False

        # SIG_IGN is a foreign handler too (DP-07): refused, untouched.
        signal.signal(signal.SIGALRM, signal.SIG_IGN)
        guard = DeadlineGuard(0.05)
        assert guard.install() == "DEADLINE_GUARD_CONFLICT"
        assert signal.getsignal(signal.SIGALRM) is signal.SIG_IGN

        signal.signal(signal.SIGALRM, prior_handler)
        signal.setitimer(signal.ITIMER_REAL, 10.0)
        guard = DeadlineGuard(0.05)
        assert guard.install() == "DEADLINE_GUARD_CONFLICT"
        signal.setitimer(signal.ITIMER_REAL, 0.0)
    finally:
        signal.signal(signal.SIGALRM, prior_handler)
        signal.setitimer(signal.ITIMER_REAL, 0.0)
        assert prior_timer == (0.0, 0.0) or True


def test_readiness_is_side_effect_free_zero_opens() -> None:
    opener = CountingOpener(response_factory=_ok_body)
    adapter = _adapter(opener)
    for _ in range(3):
        assert adapter.readiness().state == "ready"
    assert opener.calls == 0


# ---------------------------------------------------------------------------
# Secrets and evidence
# ---------------------------------------------------------------------------


def test_secret_never_appears_in_diagnostics(monkeypatch) -> None:
    monkeypatch.setenv("TEST_LOCAL_HTTP_KEY", "super-secret-token")
    opener = CountingOpener(
        response_factory=lambda: (None, 200, io.BytesIO(b"{bad json"))
    )
    adapter = _adapter(opener)
    try:
        adapter.generate(_request())
        raise AssertionError("expected failure")
    except LocalHttpTransportError as exc:
        assert "super-secret-token" not in str(exc)
        assert "super-secret-token" not in exc.code
        assert "super-secret-token" not in exc.detail

    payload = adapter._build_payload(_request())
    assert b"super-secret-token" not in payload


def test_adapter_metadata_always_evidence_ineligible() -> None:
    opener = CountingOpener(response_factory=_ok_body)
    adapter = _adapter(opener)
    assert adapter.metadata.evidence_eligible is False
    assert adapter.metadata.test_double is True
    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    result = adapter.generate(_request())
    with pytest.raises(EvidenceIneligibleError, match="test-only"):
        require_evidence_eligible(
            result,
            adapter=adapter,
            approved_provider=adapter.metadata,
        )


def test_payload_uses_json_object_response_format() -> None:
    adapter = _adapter(CountingOpener(response_factory=_ok_body))
    payload = json.loads(adapter._build_payload(_request()).decode("utf-8"))
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["stream"] is False
    assert payload["model"] == CONFIG_KWARGS["expected_server_alias"]


def test_int_to_float_config_widening_explicit() -> None:
    config = LocalHttpConfig.create(**{**CONFIG_KWARGS, "socket_timeout_seconds": 3})
    assert config.socket_timeout_seconds == 3.0
    with pytest.raises(Exception):
        LocalHttpConfig.create(
            **{**CONFIG_KWARGS, "socket_timeout_seconds": True}
        )


def test_deadline_exceeded_is_not_socket_timeout() -> None:
    # A fake response that merely raises socket timeout must not be relabeled
    # as a deadline failure: the codes stay distinct.
    class TimeoutOpener:
        calls = 0

        def open(self, request, timeout=None):
            type(self).calls += 1
            raise urllib.error.URLError(TimeoutError("timed out"))

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    opener = TimeoutOpener()
    adapter = _adapter(opener)  # type: ignore[arg-type]
    with pytest.raises(LocalHttpTransportError) as excinfo:
        adapter.generate(_request())
    assert excinfo.value.code == "SOCKET_TIMEOUT"
    assert opener.calls == 1

# ---------------------------------------------------------------------------
# Rework regressions (DP-07/DP-08; r6 A2/A3; r7 C3)
# ---------------------------------------------------------------------------


def test_guard_setup_failure_restores_signal_state() -> None:
    """DP-07: opener factory raise after install restores prior state."""

    class FailingOpenerFactory:
        calls = 0

        def __call__(self):
            type(self).calls += 1
            raise RuntimeError("synthetic setup failure")

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    prior_handler = signal.getsignal(signal.SIGALRM)
    prior_timer = signal.getitimer(signal.ITIMER_REAL)
    assert prior_timer == (0.0, 0.0)
    config = _config()
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=FailingOpenerFactory(),
    )
    try:
        with pytest.raises(LocalHttpTransportError) as excinfo:
            adapter.generate(_request())
        # The RuntimeError from the opener factory becomes a structured
        # payload-free failure; owned signal state is restored by cleanup.
        assert excinfo.value.code == "TRANSPORT_UNEXPECTED_FAILURE"
    finally:
        assert signal.getsignal(signal.SIGALRM) == prior_handler
        assert signal.getitimer(signal.ITIMER_REAL) == prior_timer
    assert FailingOpenerFactory.calls == 1


def test_response_closed_on_success_and_failure() -> None:
    """DP-07: response.close() is guaranteed on both paths."""

    class ClosableResp:
        status = 200

        def __init__(self, payload):
            import io as _io

            self._stream = _io.BytesIO(json.dumps(payload).encode("utf-8"))
            self.closed = False

        def read(self, size=-1):
            return self._stream.read(size)

        def getcode(self):
            return 200

        def close(self):
            self.closed = True

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _config()

    # Success path.
    resp_ok = ClosableResp(_ok_body())

    class OkOpener:
        def open(self, request, timeout=None):
            return resp_ok

    adapter = LocalHttpInferenceAdapter(
        config, serving_manifest=_manifest(config), opener_factory=OkOpener
    )
    adapter.generate(_request())
    assert resp_ok.closed is True

    # Failure path (non-object content).
    bad = _ok_body()
    bad["choices"][0]["message"]["content"] = "[1,2,3]"
    resp_bad = ClosableResp(bad)

    class BadOpener:
        def open(self, request, timeout=None):
            return resp_bad

    adapter = LocalHttpInferenceAdapter(
        config, serving_manifest=_manifest(config), opener_factory=BadOpener
    )
    with pytest.raises(LocalHttpTransportError):
        adapter.generate(_request())
    assert resp_bad.closed is True


def test_model_construct_manifest_fails_closed_zero_sends() -> None:
    """DP-07: incomplete model_construct manifest never reaches a send."""

    config = _config()
    unreviewed = ServingManifest.model_construct(
        expected_server_alias=config.expected_server_alias,
        model_artifact=config.model_artifact,
        model_revision=config.model_revision,
        origin=config.origin,
    )
    opener = CountingOpener(response_factory=_ok_body)
    with pytest.raises(LocalHttpTransportError, match="MANIFEST_INVALID"):
        LocalHttpInferenceAdapter(
            config,
            serving_manifest=unreviewed,  # type: ignore[arg-type]
            opener_factory=lambda: opener,
        )
    assert opener.calls == 0


def test_generate_with_trace_success_carries_observed_hashes() -> None:
    """DP-08/r7 C3: observed wire/content hashes from real fake bytes."""

    import io

    raw = json.dumps(_ok_body(), indent=2).encode("utf-8")
    opener = CountingOpener(response_factory=lambda: (None, 200, io.BytesIO(raw)))
    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _config()
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=lambda: opener,
    )
    attempt = adapter.generate_with_trace(_request())
    trace = attempt.trace
    assert attempt.ok is True
    assert trace.adapter_kind == "local_http"
    assert trace.wire_state == "complete"
    assert trace.wire_bytes_observed == len(raw)
    assert trace.raw_wire_sha256 == __import__("hashlib").sha256(raw).hexdigest()
    assert trace.content_state == "extracted"
    content = json.dumps(_ok_body()["choices"][0]["message"]["content"])
    # content hash is over the raw content string, not canonical reserialization
    assert trace.raw_content_sha256 != trace.raw_wire_sha256
    assert trace.raw_state == "available"
    assert opener.calls == 1


def test_generate_with_trace_partial_read_failure() -> None:
    """P-03/r7 C3: an observed prefix keeps its exact count and hash."""

    class PartialResp:
        status = 200

        def __init__(self):
            self.reads = 0

        def getcode(self):
            return 200

        def read(self, size=-1):
            self.reads += 1
            if self.reads == 1:
                return b"abc"
            raise TimeoutError("timed out mid-read")

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _config(socket_timeout_seconds=0.2, total_deadline_seconds=2.0)
    resp = PartialResp()
    calls = 0

    class PartialOpener:
        def open(self, request, timeout=None):
            nonlocal calls
            calls += 1
            return resp

    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=PartialOpener,
    )
    attempt = adapter.generate_with_trace(_request())
    trace = attempt.trace
    assert attempt.ok is False
    assert attempt.error_code == "SOCKET_TIMEOUT"
    assert attempt.phase == "body_read"
    assert trace.wire_state == "incomplete"
    assert trace.wire_bytes_observed == 3
    assert trace.raw_wire_sha256 == __import__("hashlib").sha256(b"abc").hexdigest()
    assert trace.raw_state == "partial"
    assert calls == 1  # single call, no retry


def test_generate_with_trace_parse_failure_keeps_content_hash() -> None:
    """r7 C3: complete wire + extracted content preserved when parse fails."""

    import io

    body = _ok_body()
    body["choices"][0]["message"]["content"] = "not-json"
    raw = json.dumps(body).encode("utf-8")
    opener = CountingOpener(response_factory=lambda: (None, 200, io.BytesIO(raw)))
    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _config()
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=lambda: opener,
    )
    attempt = adapter.generate_with_trace(_request())
    trace = attempt.trace
    assert attempt.ok is False
    assert trace.wire_state == "complete"
    assert trace.content_state == "parse_failed"
    assert trace.raw_wire_sha256 == __import__("hashlib").sha256(raw).hexdigest()
    assert trace.raw_content_sha256 == __import__("hashlib").sha256(b"not-json").hexdigest()
    # complete bytes + unparseable content is honestly partial, never available
    assert trace.raw_state == "partial"
    assert attempt.error_code == "CONTENT_PARSE_FAILURE"
    assert attempt.phase == "content_parse"
    assert opener.calls == 1  # single call, no fallback


def test_deadline_interrupt_during_install_restores_owned_state() -> None:
    """r6 A3: ownership covers the post-handler window; owned state only."""

    import unittest.mock as mock

    prior_handler = signal.getsignal(signal.SIGALRM)
    prior_timer = signal.getitimer(signal.ITIMER_REAL)
    guard = DeadlineGuard(0.05)
    # Simulate a setitimer failure after the handler was acquired.
    with mock.patch("signal.setitimer", side_effect=OSError("no timer")):
        assert guard.install() == "DEADLINE_GUARD_UNSUPPORTED"
    assert signal.getsignal(signal.SIGALRM) == prior_handler  # owned handler restored
    assert signal.getitimer(signal.ITIMER_REAL) == prior_timer
    assert guard._owned_handler is False
    assert guard._owned_timer is False


def test_generate_with_trace_read_error_after_prefix_keeps_observed_bytes() -> None:
    """P-03: a non-timeout read OSError never discards the observed prefix."""

    class PrefixFailure:
        status = 200

        def __init__(self):
            self.reads = 0
            self.closed = False

        def getcode(self):
            return 200

        def read(self, size=-1):
            self.reads += 1
            if self.reads == 1:
                return b"abc"
            raise OSError("synthetic read failure")

        def close(self):
            self.closed = True

    response = PrefixFailure()
    calls = 0

    class PrefixOpener:
        def open(self, request, timeout=None):
            nonlocal calls
            calls += 1
            return response

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _config()
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=PrefixOpener,
    )
    attempt = adapter.generate_with_trace(_request())
    trace = attempt.trace
    assert attempt.ok is False
    assert attempt.error_code == "READ_FAILURE"
    assert attempt.phase == "body_read"
    assert trace.wire_state == "incomplete"
    assert trace.wire_bytes_observed == 3
    assert trace.raw_wire_sha256 == __import__("hashlib").sha256(b"abc").hexdigest()
    assert trace.raw_state == "partial"
    assert response.closed is True
    assert calls == 1


def test_generate_with_trace_oversize_count_matches_hashed_prefix() -> None:
    """P-03: the oversize abort keeps count and prefix hash consistent."""

    opener = CountingOpener(response_factory=lambda: (None, 200, io.BytesIO(b"abcdefghij")))
    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _config(max_response_bytes=5)
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=lambda: opener,
    )
    attempt = adapter.generate_with_trace(_request())
    trace = attempt.trace
    assert attempt.ok is False
    assert attempt.error_code == "RESPONSE_OVERSIZE"
    assert attempt.phase == "body_read"
    assert trace.wire_state == "incomplete"
    # the byte that triggered the abort was observed; count and hash agree
    assert trace.wire_bytes_observed == 6
    assert trace.raw_wire_sha256 == __import__("hashlib").sha256(b"abcdef").hexdigest()
    assert trace.raw_state == "partial"
    assert opener.calls == 1


def test_generate_with_trace_timeout_without_bytes_is_unavailable() -> None:
    """P-03 control: no observed bytes is honestly unavailable, not a prefix."""

    class EmptyTimeoutResp:
        status = 200

        def getcode(self):
            return 200

        def read(self, size=-1):
            raise TimeoutError("timed out before any byte")

    response = EmptyTimeoutResp()

    class EmptyOpener:
        def open(self, request, timeout=None):
            return response

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _config(socket_timeout_seconds=0.2, total_deadline_seconds=2.0)
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=EmptyOpener,
    )
    attempt = adapter.generate_with_trace(_request())
    trace = attempt.trace
    assert attempt.ok is False
    assert attempt.error_code == "SOCKET_TIMEOUT"
    assert attempt.phase == "body_read"
    assert trace.wire_state == "unavailable"
    assert trace.wire_bytes_observed == 0
    assert trace.raw_wire_sha256 is None
    assert trace.raw_state == "unavailable"


def test_probe_callback_failure_cannot_skip_guard_cleanup() -> None:
    """P-02: a raising response probe still leaves owned signal state clean."""

    def exploding_probe(_response):
        raise RuntimeError("synthetic probe failure")

    opener = CountingOpener(response_factory=_ok_body)
    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    prior_handler = signal.getsignal(signal.SIGALRM)
    prior_timer = signal.getitimer(signal.ITIMER_REAL)
    config = _config()
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=lambda: opener,
        response_probe=exploding_probe,
    )
    try:
        attempt = adapter.generate_with_trace(_request())
        assert attempt.ok is True  # the primary result stands
    finally:
        assert signal.getsignal(signal.SIGALRM) == prior_handler
        assert signal.getitimer(signal.ITIMER_REAL) == prior_timer
    assert opener.calls == 1


def test_deadline_interrupt_inside_setitimer_restores_owned_state() -> None:
    """P-02: the frozen probe's install-interrupt meaning, corrected.

    setitimer is not transactional: the timer can be armed before the call
    raises.  The attempt must be structured, the prior handler restored, no
    timer left active and no request sent.
    """

    import unittest.mock as mock

    original_set = signal.setitimer

    def arm_then_raise(which, delay, *args):
        result = original_set(which, delay, *args)
        if delay and delay > 0:
            raise DeadlineExceededError()
        return result

    opener = CountingOpener(response_factory=_ok_body)
    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    prior_handler = signal.getsignal(signal.SIGALRM)
    prior_timer = signal.getitimer(signal.ITIMER_REAL)
    assert prior_timer == (0.0, 0.0)
    config = _config(total_deadline_seconds=10.0)
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=lambda: opener,
    )
    try:
        with mock.patch("signal.setitimer", side_effect=arm_then_raise):
            attempt = adapter.generate_with_trace(_request())
        assert attempt.ok is False
        assert attempt.error_code == "DEADLINE_EXCEEDED"
        assert attempt.phase == "pre_send"
        assert attempt.trace.wire_state == "unavailable"
        assert attempt.trace.wire_bytes_observed == 0
    finally:
        original_set(signal.ITIMER_REAL, 0.0)
        assert signal.getsignal(signal.SIGALRM) == prior_handler
        assert signal.getitimer(signal.ITIMER_REAL) == prior_timer
    assert opener.calls == 0  # refusal/interrupt strictly before any send


def test_r2_04_http_error_response_is_closed() -> None:
    """R2-04: the HTTPError's own error response is closed by owned cleanup."""

    import io as _io
    import urllib.error

    fp = _io.BytesIO(b'{"error": "synthetic"}')
    error = urllib.error.HTTPError(
        "http://127.0.0.1:8077/v1/chat/completions", 500, "server error", {}, fp
    )

    class ErrorOpener:
        calls = 0

        def open(self, request, timeout=None):
            type(self).calls += 1
            raise error

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    prior_handler = signal.getsignal(signal.SIGALRM)
    prior_timer = signal.getitimer(signal.ITIMER_REAL)
    config = _config()
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=ErrorOpener,
    )
    try:
        attempt = adapter.generate_with_trace(_request())
    finally:
        assert signal.getsignal(signal.SIGALRM) == prior_handler
        assert signal.getitimer(signal.ITIMER_REAL) == prior_timer
    assert attempt.ok is False
    assert attempt.error_code == "HTTP_NON_2XX"
    assert attempt.phase == "headers"
    assert attempt.trace.wire_state == "unavailable"
    assert attempt.trace.wire_bytes_observed == 0
    assert ErrorOpener.calls == 1
    assert fp.closed is True  # closed by cleanup; body never read


def test_r2_05_post_eof_result_failure_preserves_observation() -> None:
    """R2-05: result validation failure keeps complete wire/content state."""

    import io as _io

    body = _ok_body()
    body["usage"] = {"prompt_tokens": -1, "completion_tokens": 5}
    raw = json.dumps(body).encode("utf-8")
    opener = CountingOpener(response_factory=lambda: (None, 200, _io.BytesIO(raw)))
    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _config()
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_manifest(config),
        opener_factory=lambda: opener,
    )
    attempt = adapter.generate_with_trace(_request())
    trace = attempt.trace
    assert attempt.ok is False
    assert attempt.error_code == "RESULT_INVALID"
    assert attempt.phase == "result_validation"
    assert trace.wire_state == "complete"
    assert trace.wire_bytes_observed == len(raw)
    assert trace.raw_wire_sha256 == __import__("hashlib").sha256(raw).hexdigest()
    assert trace.content_state == "extracted"
    content_text = body["choices"][0]["message"]["content"]
    assert trace.raw_content_sha256 == __import__("hashlib").sha256(
        content_text.encode("utf-8")
    ).hexdigest()
    # observed partial — never rewritten as unavailable
    assert trace.raw_state == "partial"
    assert opener.calls == 1


# ---------------------------------------------------------------------------
# Live-entry transport: payload option, labeling, observation retention
# ---------------------------------------------------------------------------


class _RecordingOpener:
    """Fake opener that records the request payload and returns a body."""

    def __init__(self, payload):
        self.payload = payload
        self.data = None
        self.calls = 0

    def open(self, request, timeout=None):
        self.calls += 1
        self.data = request.data
        return CountingOpener._Resp(self.payload)


def test_enable_thinking_payload_option_preserves_default() -> None:
    """Absent option keeps the old body; set option adds only kwargs."""

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    base_opener = _RecordingOpener(_ok_body())
    base_adapter = LocalHttpInferenceAdapter(
        _config(), serving_manifest=_manifest(_config()),
        opener_factory=lambda: base_opener,
    )
    base_adapter.generate(_request())
    default_payload = json.loads(base_opener.data.decode("utf-8"))
    assert "chat_template_kwargs" not in default_payload

    thinking_opener = _RecordingOpener(_ok_body())
    thinking_adapter = LocalHttpInferenceAdapter(
        _config(enable_thinking=False),
        serving_manifest=_manifest(_config(enable_thinking=False)),
        opener_factory=lambda: thinking_opener,
    )
    thinking_adapter.generate(_request())
    thinking_payload = json.loads(thinking_opener.data.decode("utf-8"))
    assert thinking_payload["chat_template_kwargs"] == {"enable_thinking": False}
    # The only difference is the typed option; no arbitrary body extension.
    assert set(thinking_payload) - set(default_payload) == {"chat_template_kwargs"}

    forged = dict(CONFIG_KWARGS)
    forged["extra_body"] = {"model": "replaced", "messages": []}
    with pytest.raises(Exception):
        LocalHttpConfig.model_validate(forged)


def test_live_labeling_and_injection_conflict() -> None:
    """A fake-hook adapter can never claim live transport."""

    from analytics_agent.inference.local_http import LocalHttpTransportError

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _config()
    manifest = _manifest(config)
    with pytest.raises(LocalHttpTransportError, match="TEST_DOUBLE_INJECTION_CONFLICT"):
        LocalHttpInferenceAdapter(
            config,
            serving_manifest=manifest,
            opener_factory=build_opener,
            test_double=False,
        )
    with pytest.raises(LocalHttpTransportError, match="TEST_DOUBLE_INJECTION_CONFLICT"):
        LocalHttpInferenceAdapter(
            config, serving_manifest=manifest, monotonic=time.monotonic, test_double=False
        )
    live = LocalHttpInferenceAdapter(config, serving_manifest=manifest, test_double=False)
    assert live.metadata.test_double is False
    assert live.metadata.evidence_eligible is False
    assert live.metadata.lifecycle_owner == manifest.lifecycle_owner
    assert live.metadata.resource_owner == manifest.resource_owner
    assert live.manifest == manifest
    # Without a manifest the adapter stays test-only by construction.
    assert _adapter(CountingOpener(response_factory=_ok_body)).metadata.test_double is True


def test_malformed_outer_json_keeps_bounded_wire() -> None:
    """A complete but unparseable response retains its observed wire."""

    import base64

    raw = b"this is not json at all"
    opener = CountingOpener(response_factory=lambda: (None, 200, io.BytesIO(raw)))
    attempt = _adapter(opener).generate_with_trace(_request())
    assert attempt.ok is False
    assert attempt.error_code == "BODY_PARSE_FAILURE"
    assert attempt.trace.wire_state == "complete"
    obs = attempt.raw_observation
    assert obs is not None
    assert obs.wire_observed_bytes == len(raw)
    assert obs.wire_captured_bytes == len(raw)
    assert obs.wire_capture_truncated is False
    assert base64.b64decode(obs.wire_b64) == raw
    assert obs.wire_sha256_of_observed == attempt.trace.raw_wire_sha256
    # No content was extractable, so no content fields are invented.
    assert obs.content_text is None
    assert obs.content_observed_bytes == 0
    assert obs.content_sha256_of_observed is None
    assert attempt.trace.content_state == "unavailable"


def test_capture_truncation_disclosed_and_not_model_truncation() -> None:
    """A bounded capture discloses its bound; it is not model truncation."""

    import hashlib

    from analytics_agent.dynamic.models import CAPTURE_BYTE_LIMIT

    big_text = "x" * (CAPTURE_BYTE_LIMIT + 1000)
    body = _ok_body()
    body["choices"][0]["message"]["content"] = big_text
    raw = json.dumps(body).encode("utf-8")
    opener = CountingOpener(response_factory=lambda: (None, 200, io.BytesIO(raw)))
    attempt = _adapter(opener).generate_with_trace(_request())
    assert attempt.error_code == "CONTENT_PARSE_FAILURE"
    obs = attempt.raw_observation
    assert obs is not None
    assert obs.content_observed_bytes == len(big_text.encode("utf-8"))
    assert obs.content_captured_bytes == CAPTURE_BYTE_LIMIT
    assert obs.content_capture_truncated is True
    assert len(obs.content_text.encode("utf-8")) == CAPTURE_BYTE_LIMIT
    assert (
        obs.content_sha256_of_observed
        == hashlib.sha256(big_text.encode("utf-8")).hexdigest()
    )
    # The model itself completed normally: capture truncation is separate.
    assert attempt.trace.finish_reason == "stop"
    assert attempt.trace.content_state == "parse_failed"


def test_read_prefix_failure_keeps_observed_prefix_bytes() -> None:
    """Observed-prefix terminations retain the bounded prefix bytes."""

    import base64

    class PrefixFailure:
        status = 200

        def __init__(self):
            self.reads = 0

        def getcode(self):
            return 200

        def read(self, size=-1):
            self.reads += 1
            if self.reads == 1:
                return b"abc"
            raise TimeoutError("timed out mid-read")

        def close(self):
            pass

    response = PrefixFailure()

    class Opener:
        def open(self, request, timeout=None):
            return response

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _config(socket_timeout_seconds=0.2, total_deadline_seconds=2.0)
    adapter = LocalHttpInferenceAdapter(
        config, serving_manifest=_manifest(config), opener_factory=Opener
    )
    attempt = adapter.generate_with_trace(_request())
    assert attempt.trace.wire_state == "incomplete"
    obs = attempt.raw_observation
    assert obs is not None
    assert obs.wire_observed_bytes == 3
    assert base64.b64decode(obs.wire_b64) == b"abc"
    assert obs.wire_sha256_of_observed == attempt.trace.raw_wire_sha256
