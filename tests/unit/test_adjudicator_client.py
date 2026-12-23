import time
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from adjudicator.circuit_breaker import CircuitBreaker, CircuitState
from adjudicator.client import AdjudicatorClient
from adjudicator.prompt import PromptBuilder
from adjudicator.providers.base import (
    AdjudicationUsage,
    ProviderBadResponse,
    ProviderClientError,
    ProviderRateLimited,
    ProviderResult,
    ProviderServerError,
)
from adjudicator.token_bucket import TokenBucket
from common.config import AdjudicatorSettings
from common.metrics import adjudicator_requests_total
from common.schemas import EscalateMessage

_VALID_JSON = (
    '{"decision": "ALLOW", "score_toxic": 0.1, "score_severe": 0.1, '
    '"score_obscene": 0.1, "score_threat": 0.1, "score_insult": 0.1, '
    '"score_identity": 0.1, "rationale": "ok"}'
)


class FakeProvider:
    def __init__(self, name: str, results: list):
        self.name = name
        self._results = list(results)
        self.calls: list[str] = []

    async def complete(self, *, prompt: str, timeout: float) -> ProviderResult:
        self.calls.append(prompt)
        item = self._results.pop(0)
        if isinstance(item, Exception):
            raise item
        return ProviderResult(
            raw_text=item, usage=AdjudicationUsage(prompt_tokens=1, completion_tokens=1)
        )


def _settings(**overrides) -> AdjudicatorSettings:
    defaults = {
        "groq_api_key": "k",
        "gemini_api_key": "k",
        "retry_max": 0,
        "database_url": "postgresql://fake/db",
    }
    defaults.update(overrides)
    return AdjudicatorSettings(**defaults)


def _message() -> EscalateMessage:
    return EscalateMessage(
        id="01a01982-4c32-7782-9857-43f3fff3a7ec",
        post_uri="at://did:plc:abc/app.bsky.feed.post/xyz",
        author_hash="a" * 32,
        text="hello",
        text_normalized="hello",
        lang_predicted="en",
        lang_declared="en",
        lang_confidence=0.9,
        tier1_score_toxic=0.5,
        tier1_model_version="tier1-onnx-fake",
        source="live",
        event_time_us=1,
        escalated_time_us=2,
    )


def _prompt_builder(tmp_path: Path) -> PromptBuilder:
    template = tmp_path / "adjudicate_v1.txt"
    template.write_text("lang={lang} text={text} score={tier1_score_toxic}", encoding="utf-8")
    return PromptBuilder(template)


def _client(providers, tmp_path, **settings_overrides):
    breakers = {p.name: CircuitBreaker(failure_threshold=5, open_seconds=30.0) for p in providers}
    buckets = {p.name: TokenBucket(capacity=1000, refill_per_second=1000) for p in providers}
    return AdjudicatorClient(
        providers=providers,
        breakers=breakers,
        buckets=buckets,
        prompt_builder=_prompt_builder(tmp_path),
        settings=_settings(**settings_overrides),
    )


async def test_success_returns_verdict_outcome(tmp_path):
    groq = FakeProvider("groq", [_VALID_JSON])
    client = _client([groq], tmp_path)

    outcome = await client.adjudicate(_message())

    assert outcome.kind == "verdict"
    assert outcome.provider == "groq"
    assert outcome.response.decision == "ALLOW"


async def test_invalid_json_triggers_repair_then_succeeds(tmp_path):
    groq = FakeProvider("groq", ["not json", _VALID_JSON])
    client = _client([groq], tmp_path)

    outcome = await client.adjudicate(_message())

    assert outcome.kind == "verdict"
    assert len(groq.calls) == 2  # original + repair


async def test_invalid_json_twice_goes_to_dlq(tmp_path):
    groq = FakeProvider("groq", ["not json", "still not json"])
    client = _client([groq], tmp_path)

    outcome = await client.adjudicate(_message())

    assert outcome.kind == "dlq"
    assert outcome.reason == "validation_failed_after_repair"


async def test_failover_to_second_provider_on_server_error(tmp_path):
    groq = FakeProvider("groq", [ProviderServerError("down")])
    gemini = FakeProvider("gemini", [_VALID_JSON])
    client = _client([groq, gemini], tmp_path)

    outcome = await client.adjudicate(_message())

    assert outcome.kind == "verdict"
    assert outcome.provider == "gemini"


async def test_all_providers_exhausted_goes_to_dlq(tmp_path):
    groq = FakeProvider("groq", [ProviderServerError("down")])
    gemini = FakeProvider("gemini", [ProviderServerError("also down")])
    client = _client([groq, gemini], tmp_path)

    outcome = await client.adjudicate(_message())

    assert outcome.kind == "dlq"
    assert outcome.reason == "all_providers_failed"


async def test_open_circuit_skips_provider_without_calling_it(tmp_path):
    groq = FakeProvider("groq", [ProviderServerError("unused")])
    gemini = FakeProvider("gemini", [_VALID_JSON])

    breakers = {
        "groq": CircuitBreaker(failure_threshold=1, open_seconds=30.0),
        "gemini": CircuitBreaker(5, 30.0),
    }
    # real time.monotonic(), matching what the client itself calls internally —
    # a fake/zeroed timestamp here would make the real elapsed-time check in
    # allow_request() look like the cooldown already passed.
    breakers["groq"].record_failure(now=time.monotonic())  # trips it open after 1 failure
    buckets = {"groq": TokenBucket(1000, 1000), "gemini": TokenBucket(1000, 1000)}

    client = AdjudicatorClient(
        providers=[groq, gemini],
        breakers=breakers,
        buckets=buckets,
        prompt_builder=_prompt_builder(tmp_path),
        settings=_settings(),
    )

    outcome = await client.adjudicate(_message())

    assert outcome.kind == "verdict"
    assert outcome.provider == "gemini"
    assert groq.calls == []  # never called — breaker skipped it


class RecordingBucket:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def acquire(self) -> None:
        self._events.append("acquire")


class RecordingProvider(FakeProvider):
    def __init__(self, name: str, results: list, events: list[str]):
        super().__init__(name, results)
        self._events = events

    async def complete(self, *, prompt: str, timeout: float) -> ProviderResult:
        self._events.append("call")
        return await super().complete(prompt=prompt, timeout=timeout)


async def test_each_retry_and_repair_waits_for_the_bucket(tmp_path):
    events: list[str] = []
    provider = RecordingProvider(
        "gemini",
        [ProviderServerError("down"), ProviderServerError("down"), "not json", _VALID_JSON],
        events,
    )
    client = AdjudicatorClient(
        providers=[provider],
        breakers={"gemini": CircuitBreaker(failure_threshold=5, open_seconds=30.0)},
        buckets={"gemini": RecordingBucket(events)},
        prompt_builder=_prompt_builder(tmp_path),
        settings=_settings(retry_max=2, retry_base_delay_seconds=0.0),
    )

    outcome = await client.adjudicate(_message())

    assert outcome.kind == "verdict"
    assert events == ["acquire", "call"] * 4


async def test_bad_response_fails_over_without_retrying_or_charging_the_breaker(tmp_path):
    gemini = FakeProvider("gemini", [ProviderBadResponse("no candidates")])
    groq = FakeProvider("groq", [_VALID_JSON])
    client = _client([gemini, groq], tmp_path, retry_max=2)
    breaker = CircuitBreaker(failure_threshold=1, open_seconds=30.0)
    client._breakers["gemini"] = breaker
    counter = adjudicator_requests_total.labels(provider="gemini", outcome="bad_response")
    before = counter._value.get()

    outcome = await client.adjudicate(_message())

    assert outcome.kind == "verdict"
    assert outcome.provider == "groq"
    assert len(gemini.calls) == 1
    assert breaker.state == CircuitState.CLOSED
    assert counter._value.get() == before + 1


async def test_bad_response_from_every_provider_goes_to_dlq(tmp_path):
    gemini = FakeProvider("gemini", [ProviderBadResponse("no candidates")])
    groq = FakeProvider("groq", [ProviderBadResponse("no choices")])
    client = _client([gemini, groq], tmp_path)

    outcome = await client.adjudicate(_message())

    assert outcome.kind == "dlq"
    assert outcome.reason == "all_providers_failed"


async def test_bad_response_to_the_repair_call_goes_to_dlq(tmp_path):
    gemini = FakeProvider("gemini", ["not json", ProviderBadResponse("no candidates")])
    client = _client([gemini], tmp_path)

    outcome = await client.adjudicate(_message())

    assert outcome.kind == "dlq"
    assert outcome.reason == "repair_call_failed"


@pytest.mark.parametrize(
    "failure",
    [ProviderClientError("400"), ProviderBadResponse("no candidates"), KeyError("boom")],
    ids=["client-error", "bad-response", "unexpected"],
)
async def test_half_open_probe_is_released_after_an_unjudged_attempt(tmp_path, failure):
    gemini = FakeProvider("gemini", [failure])
    client = _client([gemini], tmp_path)
    breaker = CircuitBreaker(failure_threshold=1, open_seconds=0.0)
    breaker.record_failure(now=time.monotonic())
    client._breakers["gemini"] = breaker

    if isinstance(failure, KeyError):
        with pytest.raises(KeyError):
            await client.adjudicate(_message())
    else:
        await client.adjudicate(_message())

    assert gemini.calls  # the probe was made
    assert breaker.allow_request(time.monotonic()) is True


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ProviderClientError("body quoting hello", status=401), 401),
        (ProviderRateLimited("body quoting hello", status=429), 429),
        (ProviderServerError("body quoting hello", status=503), 503),
        (ProviderServerError("connection reset"), None),
        (ProviderBadResponse("reply has no candidates"), None),
    ],
)
async def test_provider_failure_is_logged_without_its_message(tmp_path, error, status):
    client = _client([FakeProvider("gemini", [error])], tmp_path)

    with capture_logs() as logs:
        await client.adjudicate(_message())

    assert logs == [
        {
            "event": "adjudicator_provider_failed",
            "log_level": "warning",
            "provider": "gemini",
            "error_type": type(error).__name__,
            "status": status,
            "repair": False,
        }
    ]


async def test_failed_repair_call_is_logged(tmp_path):
    error = ProviderServerError("body quoting hello", status=500)
    client = _client([FakeProvider("gemini", ["not json", error])], tmp_path)

    with capture_logs() as logs:
        await client.adjudicate(_message())

    assert [(e["event"], e["status"], e["repair"]) for e in logs] == [
        ("adjudicator_provider_failed", 500, True)
    ]


async def test_reply_still_invalid_after_repair_is_logged_without_its_text(tmp_path):
    client = _client([FakeProvider("gemini", ["not json", "hello again"])], tmp_path)

    with capture_logs() as logs:
        await client.adjudicate(_message())

    assert logs == [
        {
            "event": "adjudicator_reply_invalid",
            "log_level": "warning",
            "provider": "gemini",
        }
    ]


async def test_success_logs_nothing(tmp_path):
    client = _client([FakeProvider("gemini", [_VALID_JSON])], tmp_path)

    with capture_logs() as logs:
        await client.adjudicate(_message())

    assert logs == []
