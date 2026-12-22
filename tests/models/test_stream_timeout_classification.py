"""流内空闲超时（如 no stream progress）的分类与回归测试。"""
from __future__ import annotations

import httpx

from plugins.models.contract import (
    InvalidRequestError,
    ModelError,
    ModelTimeoutError,
    QuotaError,
    http_status_error,
    provider_stream_error,
)


def test_provider_stream_error_classifies_idle_timeout_as_retryable() -> None:
    samples = (
        {"message": 'agy_tui_error: agy: no stream progress in 110s:\n  /tmp/avatar.png"\n  3 image(s)'},
        {"message": "agy: no stream progress in 110s: /tmp/credit.png"},
        {"message": "agy: no stream progress in 110s:\n  /tmp/safety_credit.png\n  quota"},
        {"message": "upstream request timed out while streaming"},
        {"message": "stream idle timeout waiting for model chunk"},
        {"message": "gateway timeout from upstream proxy"},
        {"message": "context deadline exceeded"},
    )
    for payload in samples:
        exc = provider_stream_error(payload)
        parsed = ModelError.read(exc)
        assert isinstance(parsed, ModelTimeoutError), payload
        assert parsed.retryable is True, payload


def test_provider_stream_error_does_not_misclassify_field_echo_as_timeout() -> None:
    samples = (
        {"message": "invalid value for field prompt: request timed out"},
        {"code": "4222", "message": "invalid parameter: gateway timeout"},
        {"code": "4222", "message": "invalid parameter: stream idle timeout"},
    )
    for payload in samples:
        exc = provider_stream_error(payload)
        parsed = ModelError.read(exc)
        assert not isinstance(parsed, ModelTimeoutError), payload
        assert parsed.retryable is False, payload


def test_http_400_with_timeout_words_does_not_misclassify_as_timeout() -> None:
    response = httpx.Response(
        400,
        json={"error": {"code": "invalid_request_error", "message": "your prompt says no stream progress"}},
    )
    exc = http_status_error(response, secret="")
    assert exc is not None
    parsed = ModelError.read(exc)
    assert isinstance(parsed, InvalidRequestError)
    assert not isinstance(parsed, ModelTimeoutError)
    assert parsed.retryable is False


def test_provider_stream_error_keeps_quota_classification_priority() -> None:
    samples = (
        {"code": "insufficient_quota", "message": "quota exceeded; request timed out"},
        {"code": "insufficient_quota", "message": "agy: no stream progress in 110s"},
        {"message": "insufficient quota: stream timeout"},
    )
    for payload in samples:
        exc = provider_stream_error(payload)
        parsed = ModelError.read(exc)
        assert isinstance(parsed, QuotaError), payload
        assert parsed.retryable is False, payload
