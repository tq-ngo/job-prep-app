import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel

from app.ai.embedder import generate_embedding
from app.ai.gemini_client import (
    GeminiConfigError,
    GeminiThrottled,
    GeminiTransientError,
    GeminiTruncatedError,
    embed_text,
    gemini_quota_guard,
    generate_structured,
    generate_text,
)
from app.config import settings


class _SampleSchema(BaseModel):
    skills: list[str]


def _make_fake_client(*, generate_content=None, embed_content=None, get=None):
    client = MagicMock()
    client.aio.models.generate_content = generate_content or AsyncMock()
    client.aio.models.embed_content = embed_content or AsyncMock()
    client.aio.models.get = get or AsyncMock()
    return client


def _text_response(text: str, finish_reason: str = "STOP", parsed=None):
    return SimpleNamespace(
        text=text,
        parsed=parsed,
        candidates=[SimpleNamespace(finish_reason=finish_reason)],
        usage_metadata=SimpleNamespace(thoughts_token_count=0),
    )


@pytest.mark.unit
async def test_generate_text_returns_response_text():
    fake = _make_fake_client(
        generate_content=AsyncMock(return_value=_text_response("Hello from Gemini"))
    )
    result = await generate_text("Say hi", system_instruction="Be brief", client=fake)
    assert result == "Hello from Gemini"
    fake.aio.models.generate_content.assert_awaited_once()


@pytest.mark.unit
async def test_generate_text_raises_truncated_on_max_tokens_or_empty():
    max_tokens_client = _make_fake_client(
        generate_content=AsyncMock(return_value=_text_response("partial", finish_reason="FinishReason.MAX_TOKENS"))
    )
    with pytest.raises(GeminiTruncatedError):
        await generate_text("prompt", max_tokens=16, client=max_tokens_client)

    empty_client = _make_fake_client(
        generate_content=AsyncMock(return_value=_text_response("   "))
    )
    with pytest.raises(GeminiTruncatedError):
        await generate_text("prompt", client=empty_client)


@pytest.mark.unit
async def test_generate_text_classifies_transient_rate_limit_and_retry_delay():
    fake = _make_fake_client(
        generate_content=AsyncMock(
            side_effect=RuntimeError(
                "ResourceExhausted: 429 Resource has been exhausted (e.g. check quota). "
                "Details: [{'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': '35s'}]"
            )
        )
    )
    with pytest.raises(GeminiTransientError) as exc_info:
        await generate_text("prompt", client=fake)
    assert exc_info.value.retry_after == 35
    assert exc_info.value.is_daily_quota is False
    assert "Gemini temporarily unavailable" in str(exc_info.value)


@pytest.mark.unit
async def test_generate_text_classifies_transient_503_and_daily_quota():
    overload_client = _make_fake_client(
        generate_content=AsyncMock(
            side_effect=RuntimeError(
                "503 Service Unavailable: The model is currently overloaded. Please try again later."
            )
        )
    )
    with pytest.raises(GeminiTransientError) as exc_503:
        await generate_text("prompt", client=overload_client)
    assert exc_503.value.retry_after is None
    assert exc_503.value.is_daily_quota is False

    daily_client = _make_fake_client(
        generate_content=AsyncMock(
            side_effect=RuntimeError("429 RESOURCE_EXHAUSTED: GenerateRequestsPerDayPerProjectPerModel")
        )
    )
    with pytest.raises(GeminiTransientError) as exc_daily:
        await generate_text("prompt", client=daily_client)
    assert exc_daily.value.is_daily_quota is True


@pytest.mark.unit
@pytest.mark.parametrize(
    "raw_message",
    [
        "404 models/gemini-1.5-flash was not found",
        "API key not valid. Please pass a valid API key.",
    ],
)
async def test_generate_text_classifies_config_faults(raw_message):
    fake = _make_fake_client(generate_content=AsyncMock(side_effect=RuntimeError(raw_message)))
    with pytest.raises(GeminiConfigError, match="Gemini configuration fault"):
        await generate_text("prompt", client=fake)


@pytest.mark.unit
async def test_generate_text_passes_through_non_gemini_errors():
    raw_error = ValueError("Local formatting error")
    fake = _make_fake_client(generate_content=AsyncMock(side_effect=raw_error))
    with pytest.raises(ValueError) as exc_info:
        await generate_text("prompt", client=fake)
    assert exc_info.value is raw_error


@pytest.mark.unit
async def test_generate_structured_returns_parsed_or_validated_json():
    parsed_obj = _SampleSchema(skills=["Python", "Go"])
    parsed_client = _make_fake_client(
        generate_content=AsyncMock(return_value=_text_response("", parsed=parsed_obj))
    )
    assert await generate_structured("extract", _SampleSchema, client=parsed_client) == parsed_obj

    json_client = _make_fake_client(
        generate_content=AsyncMock(return_value=_text_response('{"skills": ["Rust"]}', parsed=None))
    )
    assert await generate_structured("extract", _SampleSchema, client=json_client) == _SampleSchema(
        skills=["Rust"]
    )


@pytest.mark.unit
async def test_embed_text_and_generate_embedding_normalize_and_validate_dims(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 4)
    fake = _make_fake_client(
        embed_content=AsyncMock(
            return_value=SimpleNamespace(embeddings=[SimpleNamespace(values=[3.0, 4.0, 0.0, 0.0])])
        )
    )
    vec = await embed_text("a" * 9000, task_type="RETRIEVAL_QUERY", client=fake)

    call_kwargs = fake.aio.models.embed_content.call_args.kwargs
    assert len(call_kwargs["contents"]) == 8000
    assert call_kwargs["config"].output_dimensionality == 4
    assert call_kwargs["config"].task_type == "RETRIEVAL_QUERY"
    assert math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0, rel_tol=1e-6)
    assert vec == pytest.approx([0.6, 0.8, 0.0, 0.0])

    # generate_embedding delegates cleanly to embed_text
    delegated = await generate_embedding("hello", task_type="RETRIEVAL_DOCUMENT", client=fake)
    assert delegated == pytest.approx([0.6, 0.8, 0.0, 0.0])

    # Wrong dimensionality raises RuntimeError
    bad_dim_client = _make_fake_client(
        embed_content=AsyncMock(
            return_value=SimpleNamespace(embeddings=[SimpleNamespace(values=[1.0, 2.0])])
        )
    )
    with pytest.raises(RuntimeError, match="Expected 4-dim embedding"):
        await embed_text("hello", client=bad_dim_client)

    # Upstream 429 classifies to GeminiTransientError
    rate_limited_client = _make_fake_client(
        embed_content=AsyncMock(side_effect=RuntimeError("429 RESOURCE_EXHAUSTED"))
    )
    with pytest.raises(GeminiTransientError):
        await embed_text("hello", client=rate_limited_client)


@pytest.mark.unit
async def test_gemini_quota_guard_reserves_slots_and_records_daily_cooldown(
    fake_redis, monkeypatch
):
    monkeypatch.setattr(settings, "GEMINI_REQUESTS_PER_MINUTE", 2)
    monkeypatch.setattr(settings, "GEMINI_SEARCH_RESERVED_RPM", 0)

    # First guarded call reserves 2 slots; second immediately throttles without entering block.
    entered = 0
    async with gemini_quota_guard(fake_redis, slots=2, priority="background"):
        entered += 1
    assert entered == 1

    with pytest.raises(GeminiThrottled) as exc_rpm:
        async with gemini_quota_guard(fake_redis, slots=1, priority="background"):
            entered += 1
    assert entered == 1
    assert exc_rpm.value.is_daily_quota is False


@pytest.mark.unit
async def test_embed_text_with_redis_records_daily_cooldown_and_short_circuits_next_call(
    fake_redis, monkeypatch
):
    monkeypatch.setattr(settings, "GEMINI_REQUESTS_PER_MINUTE", 10)
    monkeypatch.setattr(settings, "GEMINI_SEARCH_RESERVED_RPM", 0)

    daily_fail_client = _make_fake_client(
        embed_content=AsyncMock(
            side_effect=RuntimeError(
                "429 RESOURCE_EXHAUSTED: RequestsPerDay quota exceeded 'retryDelay': '120s'"
            )
        )
    )
    with pytest.raises(GeminiTransientError) as first_exc:
        await embed_text("query", client=daily_fail_client, redis=fake_redis, priority="search")
    assert first_exc.value.is_daily_quota is True
    assert daily_fail_client.aio.models.embed_content.await_count == 1

    # Subsequent call with same priority is immediately throttled without touching upstream client.
    with pytest.raises(GeminiThrottled) as second_exc:
        await embed_text("query", client=daily_fail_client, redis=fake_redis, priority="search")
    assert second_exc.value.is_daily_quota is True
    assert daily_fail_client.aio.models.embed_content.await_count == 1
