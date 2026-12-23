import json

import aiohttp
import pytest

from adjudicator.providers.base import (
    ProviderBadResponse,
    ProviderClientError,
    ProviderError,
    ProviderRateLimited,
    ProviderServerError,
    raise_for_status,
)
from adjudicator.providers.gemini import GeminiProvider
from adjudicator.providers.groq import GroqProvider


class FakeResponse:
    def __init__(self, status: int, json_body: dict | None = None) -> None:
        self.status = status
        self._json_body = json_body or {}

    async def text(self) -> str:
        return json.dumps(self._json_body)

    async def json(self) -> dict:
        return self._json_body

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *args) -> bool:
        return False


class FakeClientSession:
    def __init__(self, response: FakeResponse | None = None, raise_error: Exception | None = None):
        self._response = response
        self._raise_error = raise_error
        self.last_url: str | None = None
        self.last_kwargs: dict | None = None

    def post(self, url, **kwargs):
        self.last_url = url
        self.last_kwargs = kwargs
        if self._raise_error is not None:
            raise self._raise_error
        assert self._response is not None
        return self._response


# --- Groq ---

_GROQ_SUCCESS_BODY = {
    "choices": [{"message": {"content": '{"decision": "ALLOW"}'}}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
}


async def test_groq_parses_success_response():
    session = FakeClientSession(FakeResponse(200, _GROQ_SUCCESS_BODY))
    provider = GroqProvider(session, api_key="k", model="m", base_url="https://api.groq.com/x")

    result = await provider.complete(prompt="p", timeout=5.0)

    assert result.raw_text == '{"decision": "ALLOW"}'
    assert result.usage.prompt_tokens == 10
    assert result.usage.completion_tokens == 5


async def test_groq_sends_bearer_token_and_model():
    session = FakeClientSession(FakeResponse(200, _GROQ_SUCCESS_BODY))
    provider = GroqProvider(session, api_key="secret-key", model="m", base_url="https://x")

    await provider.complete(prompt="the prompt", timeout=5.0)

    assert session.last_kwargs["headers"]["Authorization"] == "Bearer secret-key"
    assert session.last_kwargs["json"]["model"] == "m"
    assert session.last_kwargs["json"]["messages"] == [{"role": "user", "content": "the prompt"}]


async def test_groq_pins_accept_encoding_to_avoid_brotli():
    session = FakeClientSession(FakeResponse(200, _GROQ_SUCCESS_BODY))
    provider = GroqProvider(session, api_key="k", model="m", base_url="https://x")

    await provider.complete(prompt="p", timeout=5.0)

    assert session.last_kwargs["headers"]["Accept-Encoding"] == "gzip, deflate"


async def test_groq_429_raises_rate_limited():
    session = FakeClientSession(FakeResponse(429))
    provider = GroqProvider(session, api_key="k", model="m", base_url="https://x")

    with pytest.raises(ProviderRateLimited):
        await provider.complete(prompt="p", timeout=5.0)


async def test_groq_400_raises_client_error():
    session = FakeClientSession(FakeResponse(400))
    provider = GroqProvider(session, api_key="k", model="m", base_url="https://x")

    with pytest.raises(ProviderClientError):
        await provider.complete(prompt="p", timeout=5.0)


async def test_groq_500_raises_server_error():
    session = FakeClientSession(FakeResponse(500))
    provider = GroqProvider(session, api_key="k", model="m", base_url="https://x")

    with pytest.raises(ProviderServerError):
        await provider.complete(prompt="p", timeout=5.0)


async def test_groq_connection_error_raises_server_error():
    session = FakeClientSession(raise_error=aiohttp.ClientConnectionError("boom"))
    provider = GroqProvider(session, api_key="k", model="m", base_url="https://x")

    with pytest.raises(ProviderServerError):
        await provider.complete(prompt="p", timeout=5.0)


# --- Gemini ---

_GEMINI_SUCCESS_BODY = {
    "candidates": [{"content": {"parts": [{"text": '{"decision": "BLOCK"}'}]}}],
    "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 8},
}


async def test_gemini_parses_success_response():
    session = FakeClientSession(FakeResponse(200, _GEMINI_SUCCESS_BODY))
    provider = GeminiProvider(session, api_key="k", model="m", base_url="https://gemini.x/models")

    result = await provider.complete(prompt="p", timeout=5.0)

    assert result.raw_text == '{"decision": "BLOCK"}'
    assert result.usage.prompt_tokens == 20
    assert result.usage.completion_tokens == 8


async def test_gemini_key_is_sent_in_a_header():
    session = FakeClientSession(FakeResponse(200, _GEMINI_SUCCESS_BODY))
    provider = GeminiProvider(session, api_key="secret", model="my-model", base_url="https://gemini.x")

    await provider.complete(prompt="p", timeout=5.0)

    assert session.last_url == "https://gemini.x/my-model:generateContent"
    assert "secret" not in session.last_url
    assert session.last_kwargs["headers"]["x-goog-api-key"] == "secret"


async def test_gemini_counts_thinking_tokens():
    body = {
        **_GEMINI_SUCCESS_BODY,
        "usageMetadata": {
            "promptTokenCount": 20,
            "candidatesTokenCount": 8,
            "thoughtsTokenCount": 30,
        },
    }
    session = FakeClientSession(FakeResponse(200, body))
    provider = GeminiProvider(session, api_key="k", model="m", base_url="https://x")

    result = await provider.complete(prompt="p", timeout=5.0)

    assert result.usage.prompt_tokens == 20
    assert result.usage.completion_tokens == 38


async def test_gemini_pins_accept_encoding_to_avoid_brotli():
    session = FakeClientSession(FakeResponse(200, _GEMINI_SUCCESS_BODY))
    provider = GeminiProvider(session, api_key="k", model="m", base_url="https://x")

    await provider.complete(prompt="p", timeout=5.0)

    assert session.last_kwargs["headers"]["Accept-Encoding"] == "gzip, deflate"


async def test_gemini_429_raises_rate_limited():
    session = FakeClientSession(FakeResponse(429))
    provider = GeminiProvider(session, api_key="k", model="m", base_url="https://x")

    with pytest.raises(ProviderRateLimited):
        await provider.complete(prompt="p", timeout=5.0)


async def test_gemini_500_raises_server_error():
    session = FakeClientSession(FakeResponse(500))
    provider = GeminiProvider(session, api_key="k", model="m", base_url="https://x")

    with pytest.raises(ProviderServerError):
        await provider.complete(prompt="p", timeout=5.0)


# --- Replies with no usable text ---

_SECRET = "private post words"


class RawResponse(FakeResponse):
    def __init__(self, body: str) -> None:
        super().__init__(200)
        self._body = body

    async def text(self) -> str:
        return self._body

    async def json(self) -> dict:
        return json.loads(self._body)


def _gemini_reply(candidate: object) -> str:
    return json.dumps({"candidates": [candidate], "echo": _SECRET})


def _groq_reply(choice: object) -> str:
    return json.dumps({"choices": [choice], "echo": _SECRET})


_GEMINI_BAD_BODIES = {
    "blocked": json.dumps({"promptFeedback": {"blockReason": "SAFETY"}, "echo": _SECRET}),
    "not-json": f"<html>{_SECRET}",
    "empty-body": "",
    "not-an-object": json.dumps([_SECRET]),
    "no-candidates": json.dumps({"candidates": [], "echo": _SECRET}),
    "null-candidates": json.dumps({"candidates": None, "echo": _SECRET}),
    "null-candidate": _gemini_reply(None),
    "no-content": _gemini_reply({"finishReason": "SAFETY"}),
    "no-parts": _gemini_reply({"content": {"role": "model"}}),
    "empty-parts": _gemini_reply({"content": {"parts": []}}),
    "no-text": _gemini_reply({"content": {"parts": [{}]}}),
    "null-text": _gemini_reply({"content": {"parts": [{"text": None}]}}),
    "empty-text": _gemini_reply({"content": {"parts": [{"text": ""}]}}),
}

_GROQ_BAD_BODIES = {
    "blocked": json.dumps({"error": {"message": _SECRET}}),
    "not-json": f"<html>{_SECRET}",
    "empty-body": "",
    "not-an-object": json.dumps([_SECRET]),
    "no-choices": json.dumps({"choices": [], "echo": _SECRET}),
    "null-choice": _groq_reply(None),
    "no-message": _groq_reply({"finish_reason": "content_filter"}),
    "no-content": _groq_reply({"message": {"role": "assistant"}}),
    "null-content": _groq_reply({"message": {"content": None}}),
    "empty-content": _groq_reply({"message": {"content": ""}}),
}


@pytest.mark.parametrize(
    "provider_class,body",
    [
        pytest.param(cls, body, id=f"{cls.name}-{case}")
        for cls, bodies in ((GeminiProvider, _GEMINI_BAD_BODIES), (GroqProvider, _GROQ_BAD_BODIES))
        for case, body in bodies.items()
    ],
)
async def test_reply_without_usable_text_is_a_bad_response(provider_class, body):
    session = FakeClientSession(RawResponse(body))
    provider = provider_class(session, api_key="k", model="m", base_url="https://x")

    with pytest.raises(ProviderBadResponse) as raised:
        await provider.complete(prompt=_SECRET, timeout=5.0)

    assert _SECRET not in str(raised.value)
    assert "SAFETY" not in str(raised.value)


@pytest.mark.parametrize("status", [400, 401, 429, 503])
def test_raise_for_status_keeps_the_status_code(status):
    with pytest.raises(ProviderError) as caught:
        raise_for_status(status, "body")

    assert caught.value.status == status
