import json
import traceback
from types import SimpleNamespace

import asyncpg
import orjson
import pytest
import structlog
from aiokafka.errors import IllegalStateError
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from adjudicator import service as service_module
from adjudicator.client import AdjudicateOutcome
from adjudicator.service import AdjudicatorService
from common.config import AdjudicatorSettings, ClassifierSettings
from common.dead_letter import TooManyFailures
from common.logging import configure_logging
from common.metrics import (
    adjudicator_consumer_lag,
    adjudicator_dlq_total,
    adjudicator_overflow_active,
    moderation_verdicts_total,
)
from common.schemas import AdjudicateResponse, EscalateMessage, Verdict

TOPIC = "moderation.escalate"
SECRET = "zebra-secret-post-text"


class FakeConsumer:
    def __init__(self, raw_values: list[bytes | None]) -> None:
        self._raw_values = raw_values
        self.commits = 0
        self.commit_error: Exception | None = None
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def messages(self):
        for offset, value in enumerate(self._raw_values):
            yield SimpleNamespace(topic=TOPIC, partition=2, offset=offset, value=value)

    async def commit(self) -> None:
        if self.commit_error is not None:
            raise self.commit_error
        self.commits += 1

    async def current_lag(self) -> int:
        return 0


class FakeProducer:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self.produced: list[Verdict] = []
        self.dlq: list[tuple[str, object]] = []
        self.sent: list[str] = []
        self.dlq_error: Exception | None = None

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def produce_verdict(self, verdict: Verdict) -> None:
        self.produced.append(verdict)
        self.sent.append("verdict")

    async def produce_dlq(self, reason: str, raw_payload) -> None:
        if self.dlq_error is not None:
            raise self.dlq_error
        self.dlq.append((reason, raw_payload))
        self.sent.append("dlq")


class FakeOverflowFlag:
    def __init__(self) -> None:
        self.closed = False

    async def set_active(self) -> None:
        pass

    async def clear(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True


class FakeStore:
    def __init__(self, fail: bool = False) -> None:
        self.started = False
        self.stopped = False
        self.inserted: list[tuple[Verdict, str]] = []
        self.rolled_up: list[Verdict] = []
        self._fail = fail

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def insert_verdict(self, verdict: Verdict, reason: str) -> None:
        if self._fail:
            raise asyncpg.PostgresError("database is full")
        self.inserted.append((verdict, reason))

    async def upsert_rollup(self, verdict: Verdict) -> None:
        self.rolled_up.append(verdict)


class FakeAdjudicatorClient:
    def __init__(self, outcome: AdjudicateOutcome) -> None:
        self._outcome = outcome
        self.calls: list[EscalateMessage] = []

    async def adjudicate(self, message: EscalateMessage) -> AdjudicateOutcome:
        self.calls.append(message)
        return self._outcome


def _settings() -> AdjudicatorSettings:
    return AdjudicatorSettings(
        groq_api_key="k", gemini_api_key="k", database_url="postgresql://fake/db"
    )


def _escalate_bytes(
    post_uri: str = "at://did:plc:a/app.bsky.feed.post/1",
    source: str = "live",
    tier1_score_toxic: float = 0.5,
    text: str = "hi",
) -> bytes:
    message = EscalateMessage(
        id="01a01982-4c32-7782-9857-43f3fff3a7ec",
        post_uri=post_uri,
        author_hash="a" * 32,
        text=text,
        text_normalized=text,
        lang_predicted="en",
        lang_declared="en",
        lang_confidence=0.9,
        tier1_score_toxic=tier1_score_toxic,
        tier1_model_version="tier1-onnx-fake",
        source=source,
        event_time_us=1,
        escalated_time_us=2,
    )
    return orjson.dumps(message.model_dump())


def _build(
    raw_values: list[bytes | None],
    outcome: AdjudicateOutcome,
    store: FakeStore | None = None,
    client: FakeAdjudicatorClient | None = None,
):
    consumer = FakeConsumer(raw_values)
    producer = FakeProducer()
    overflow_flag = FakeOverflowFlag()
    client = client or FakeAdjudicatorClient(outcome)
    service = AdjudicatorService(
        settings=_settings(),
        consumer=consumer,
        producer=producer,
        overflow_flag=overflow_flag,
        store=store or FakeStore(),
        client=client,
    )
    return service, consumer, producer, overflow_flag, client


def _verdict_outcome(decision: str = "BLOCK") -> AdjudicateOutcome:
    response = AdjudicateResponse(
        decision=decision,
        score_toxic=0.9,
        score_severe=0.5,
        score_obscene=0.1,
        score_threat=0.7,
        score_insult=0.3,
        score_identity=0.1,
        rationale="r",
    )
    return AdjudicateOutcome(kind="verdict", response=response, provider="groq")


async def test_verdict_outcome_is_produced_and_committed():
    response = AdjudicateResponse(
        decision="BLOCK",
        score_toxic=0.9,
        score_severe=0.5,
        score_obscene=0.1,
        score_threat=0.7,
        score_insult=0.3,
        score_identity=0.1,
        rationale="explicit threat",
    )
    outcome = AdjudicateOutcome(kind="verdict", response=response, provider="groq")
    service, consumer, producer, _flag, _client = _build([_escalate_bytes()], outcome)

    await service.run_consume_loop()

    assert len(producer.produced) == 1
    assert producer.produced[0].decision == "BLOCK"
    assert producer.produced[0].resolved_tier == 2
    assert producer.dlq == []
    assert consumer.commits == 1


@pytest.mark.parametrize(
    "reason",
    ["all_providers_failed", "validation_failed_after_repair", "repair_call_failed"],
)
async def test_every_llm_failure_still_yields_a_verdict(reason):
    store = FakeStore()
    outcome = AdjudicateOutcome(kind="dlq", reason=reason)
    service, consumer, producer, _flag, _client = _build([_escalate_bytes()], outcome, store)
    counter = moderation_verdicts_total.labels(decision="ALLOW", tier="1", lang="en", source="live")
    before = counter._value.get()
    dlq_counter = adjudicator_dlq_total.labels(reason=reason)
    dlq_before = dlq_counter._value.get()

    await service.run_consume_loop()

    assert [entry[0] for entry in producer.dlq] == [reason]
    assert len(producer.produced) == 1
    verdict = producer.produced[0]
    assert (verdict.resolved_tier, verdict.decision, verdict.low_confidence) == (1, "ALLOW", True)
    assert producer.sent == ["dlq", "verdict"]
    assert store.inserted == [(verdict, "low_conf")]
    assert counter._value.get() == before + 1
    assert dlq_counter._value.get() == dlq_before + 1
    assert consumer.commits == 1


async def test_fallback_block_is_saved_as_block():
    store = FakeStore()
    outcome = AdjudicateOutcome(kind="dlq", reason="all_providers_failed")
    service, consumer, producer, _flag, _client = _build(
        [_escalate_bytes(tier1_score_toxic=0.7)], outcome, store
    )

    await service.run_consume_loop()

    assert producer.produced[0].decision == "BLOCK"
    assert store.inserted == [(producer.produced[0], "block")]


async def test_fallback_uses_the_configured_threshold():
    outcome = AdjudicateOutcome(kind="dlq", reason="all_providers_failed")
    service, _consumer, producer, _flag, _client = _build([_escalate_bytes()], outcome)
    service._settings.tau_mid = 0.4

    await service.run_consume_loop()

    assert producer.produced[0].decision == "BLOCK"


async def test_demo_fallback_is_published_and_counted_but_not_saved():
    store = FakeStore()
    outcome = AdjudicateOutcome(kind="dlq", reason="all_providers_failed")
    service, consumer, producer, _flag, _client = _build(
        [_escalate_bytes(source="demo")], outcome, store
    )
    counter = moderation_verdicts_total.labels(decision="ALLOW", tier="1", lang="en", source="demo")
    before = counter._value.get()

    await service.run_consume_loop()

    assert len(producer.produced) == 1
    assert store.inserted == [] and store.rolled_up == []
    assert counter._value.get() == before + 1
    assert consumer.commits == 1


def test_tau_mid_default_matches_the_classifier():
    assert (
        AdjudicatorSettings.model_fields["tau_mid"].default
        == ClassifierSettings.model_fields["tau_mid"].default
        == 0.5
    )


BAD_URI = "at://did:plc:bad/app.bsky.feed.post/9"

BAD_RECORDS = [
    pytest.param(f"not valid json {SECRET}".encode(), "JSONDecodeError", id="invalid-json"),
    pytest.param(orjson.dumps({"text": SECRET}), "ValidationError", id="invalid-schema"),
    pytest.param(_escalate_bytes(post_uri=BAD_URI, text=SECRET), "RuntimeError", id="unexpected"),
    pytest.param(b"\xff\xfe " + SECRET.encode(), "JSONDecodeError", id="invalid-utf8"),
]


class FailingAdjudicatorClient(FakeAdjudicatorClient):
    async def adjudicate(self, message: EscalateMessage) -> AdjudicateOutcome:
        if message.post_uri == BAD_URI:
            raise RuntimeError(f"adjudication failed on {message.text}")
        return await super().adjudicate(message)


def _build_failing(raw_values: list[bytes]):
    outcome = _verdict_outcome()
    service, consumer, producer, _flag, _client = _build(
        raw_values, outcome, client=FailingAdjudicatorClient(outcome)
    )
    return service, consumer, producer


def _processing_failed_count() -> float:
    return adjudicator_dlq_total.labels(reason="processing_failed")._value.get()


@pytest.mark.parametrize(("bad", "error_type"), BAD_RECORDS)
async def test_failed_record_goes_to_dlq_is_committed_and_loop_continues(bad, error_type):
    service, consumer, producer = _build_failing([bad, _escalate_bytes()])
    before = _processing_failed_count()

    await service.run_consume_loop()

    assert producer.dlq == [
        (
            "processing_failed",
            {
                "topic": TOPIC,
                "partition": 2,
                "offset": 0,
                "error_type": error_type,
                "raw": bad.decode("utf-8", errors="replace"),
                "raw_truncated": False,
            },
        )
    ]
    assert len(producer.produced) == 1
    assert consumer.commits == 2
    assert _processing_failed_count() == before + 1


async def test_failed_dlq_write_raises_and_commits_nothing():
    service, consumer, producer = _build_failing(
        [_escalate_bytes(post_uri=BAD_URI, text=SECRET), _escalate_bytes()]
    )
    producer.dlq_error = ConnectionError("broker down")
    before = _processing_failed_count()

    with pytest.raises(ConnectionError) as raised:
        await service.run_consume_loop()

    assert consumer.commits == 0
    assert producer.produced == []
    assert _processing_failed_count() == before
    # the crash traceback must not chain the handling error, whose message quotes the post
    assert SECRET not in "".join(traceback.format_exception(raised.value))


async def test_nine_failures_in_a_row_are_committed_and_the_tenth_stops_the_loop():
    bad = [_escalate_bytes(post_uri=BAD_URI, text=SECRET)] * 12
    service, consumer, producer = _build_failing(bad)

    with pytest.raises(TooManyFailures) as raised:
        await service.run_consume_loop()

    assert [payload["offset"] for _reason, payload in producer.dlq] == list(range(9))
    assert consumer.commits == 9
    assert str(raised.value) == "10 records failed in a row, last error type RuntimeError"
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert SECRET not in "".join(traceback.format_exception(raised.value))


async def test_a_handled_record_resets_the_failure_count():
    service, consumer, producer = _build_failing(
        [_escalate_bytes(post_uri=BAD_URI, text=SECRET)] * 9
        + [_escalate_bytes()]
        + [_escalate_bytes(post_uri=BAD_URI, text=SECRET)] * 9
    )

    await service.run_consume_loop()

    assert len(producer.dlq) == 18
    assert consumer.commits == 19


async def test_failed_commit_raises_without_a_dlq_write():
    service, consumer, producer = _build_failing([_escalate_bytes()])
    consumer.commit_error = ConnectionError("broker down")

    with pytest.raises(ConnectionError):
        await service.run_consume_loop()

    assert producer.dlq == []


@pytest.mark.parametrize(("bad", "error_type"), BAD_RECORDS)
async def test_failed_record_log_has_position_and_no_post_content(capsys, bad, error_type):
    service, _consumer, _producer = _build_failing([bad])
    configure_logging()
    try:
        await service.run_consume_loop()
    finally:
        structlog.reset_defaults()

    output = capsys.readouterr().out
    entry = json.loads(output)
    assert entry["event"] == "adjudicator_record_handling_failed"
    assert entry["level"] == "error"
    assert (entry["topic"], entry["partition"], entry["offset"]) == (TOPIC, 2, 0)
    assert entry["error_type"] == error_type
    for leaked in (SECRET, BAD_URI, "a" * 32):
        assert leaked not in output


async def test_start_and_stop_wire_through_to_all_collaborators():
    outcome = AdjudicateOutcome(kind="dlq", reason="unused")
    store = FakeStore()
    service, consumer, producer, overflow_flag, _client = _build([], outcome, store)

    await service.start()
    assert service.is_ready() is True
    assert consumer.started and producer.started and store.started

    await service.stop()
    assert service.is_ready() is False
    assert consumer.stopped and producer.stopped and store.stopped
    assert overflow_flag.closed is True


async def test_adjudicator_saves_its_verdict():
    store = FakeStore()
    service, consumer, producer, _flag, _client = _build(
        [_escalate_bytes()], _verdict_outcome(), store
    )
    counter = moderation_verdicts_total.labels(decision="BLOCK", tier="2", lang="en", source="live")
    before = counter._value.get()

    await service.run_consume_loop()

    assert store.inserted == [(producer.produced[0], "tier2")]
    assert counter._value.get() == before + 1
    assert consumer.commits == 1


async def test_adjudicator_failed_save_goes_to_dlq_and_commits():
    service, consumer, producer, _flag, _client = _build(
        [_escalate_bytes()], _verdict_outcome(), FakeStore(fail=True)
    )

    await service.run_consume_loop()

    assert producer.dlq[0][0] == "persist_failed"
    assert consumer.commits == 1


async def test_adjudicator_counts_but_does_not_save_demo_verdicts():
    store = FakeStore()
    service, consumer, producer, _flag, _client = _build(
        [_escalate_bytes(source="demo")], _verdict_outcome(), store
    )
    counter = moderation_verdicts_total.labels(decision="BLOCK", tier="2", lang="en", source="demo")
    before = counter._value.get()

    await service.run_consume_loop()

    assert len(producer.produced) == 1
    assert store.inserted == [] and store.rolled_up == []
    assert counter._value.get() == before + 1
    assert consumer.commits == 1


async def _start_with_real_client() -> AdjudicatorService:
    service = AdjudicatorService(
        settings=_settings(),
        consumer=FakeConsumer([]),
        producer=FakeProducer(),
        overflow_flag=FakeOverflowFlag(),
        store=FakeStore(),
    )
    await service.start()
    return service


async def test_gemini_is_tried_first():
    service = await _start_with_real_client()

    assert [p.name for p in service._client._providers] == ["gemini", "groq"]

    await service.stop()


async def test_each_provider_is_paced_by_its_own_limits():
    service = await _start_with_real_client()
    buckets = service._client._buckets

    # Gemini is bound by 15 requests/minute, Groq by 8K tokens/minute.
    assert buckets["gemini"]._refill_per_second == pytest.approx(12.0 / 60)
    assert buckets["groq"]._refill_per_second == pytest.approx(8_000 / 900 * 0.8 / 60)
    assert [buckets[name]._capacity for name in ("gemini", "groq")] == [1, 1]

    await service.stop()


def test_database_url_is_required_and_sample_rate_defaults(monkeypatch):
    monkeypatch.delenv("ADJUDICATOR_DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        AdjudicatorSettings(groq_api_key="k", gemini_api_key="k", _env_file=None)
    assert _settings().allow_sample_bps == 100


class _StopLoop(Exception):
    pass


@pytest.mark.parametrize("lag", [0, 10_000])
async def test_lag_loop_survives_a_redis_error(monkeypatch, lag):
    service, consumer, _producer, flag, _client = _build([], _verdict_outcome())
    lags = [lag + 1, lag + 2]
    seen: list[float] = []

    async def current_lag() -> int:
        return lags.pop(0)

    async def unreachable() -> None:
        raise RedisConnectionError("unreachable")

    async def fake_sleep(_seconds: float) -> None:
        if len(lags) < 2:
            seen.append(adjudicator_consumer_lag._value.get())
        if not lags:
            raise _StopLoop

    consumer.current_lag = current_lag
    flag.set_active = flag.clear = unreachable
    monkeypatch.setattr(service_module.asyncio, "sleep", fake_sleep)
    adjudicator_overflow_active.set(7)

    with structlog.testing.capture_logs() as logs, pytest.raises(_StopLoop):
        await service.run_lag_reporter_loop()

    assert seen == [lag + 1, lag + 2]
    assert adjudicator_overflow_active._value.get() == 7
    assert [(e["log_level"], e["error_type"]) for e in logs] == [("warning", "ConnectionError")] * 2


@pytest.mark.parametrize("error", [IllegalStateError("revoked"), AssertionError("revoked")])
async def test_lag_loop_skips_a_tick_when_lag_cannot_be_read(monkeypatch, error):
    service, consumer, _producer, overflow_flag, _client = _build([], _verdict_outcome())
    results: list[object] = [error, 700]
    observed: list[float] = []
    sleeps = 0

    async def current_lag() -> int:
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def fake_sleep(seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            observed.append(adjudicator_consumer_lag._value.get())
        if not results:
            raise _StopLoop

    consumer.current_lag = current_lag
    adjudicator_consumer_lag.set(7)
    adjudicator_overflow_active.set(7)
    monkeypatch.setattr(service_module.asyncio, "sleep", fake_sleep)

    with structlog.testing.capture_logs() as logs, pytest.raises(_StopLoop):
        await service.run_lag_reporter_loop()

    assert observed == [7, 700]
    assert adjudicator_overflow_active._value.get() == 1
    assert [(e["log_level"], e["error_type"]) for e in logs] == [("warning", type(error).__name__)]
