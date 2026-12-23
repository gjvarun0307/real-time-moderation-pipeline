import json
import time
import traceback
from types import SimpleNamespace

import asyncpg
import orjson
import pytest
import structlog
from aiokafka.errors import IllegalStateError
from redis.exceptions import ConnectionError as RedisConnectionError

from classifier import service as service_module
from classifier.budget_guard import BudgetDecision, BudgetGuard
from classifier.service import ClassifierService
from classifier.tier1.model import Tier1Result
from common.config import ClassifierSettings
from common.dead_letter import TooManyFailures
from common.logging import configure_logging
from common.metrics import (
    classifier_budget_unavailable_total,
    classifier_consumer_lag,
    classifier_escalation_sampled_out_total,
    classifier_persist_failures_total,
    moderation_verdicts_total,
    postgres_database_bytes,
)
from common.schemas import EscalateMessage, PostsRawMessage, Verdict

TOPIC = "posts.raw"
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
        self.escalated: list[EscalateMessage] = []
        self.dlq: list[tuple[str, object]] = []
        self.dlq_error: Exception | None = None

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def produce_verdict(self, verdict: Verdict) -> None:
        self.produced.append(verdict)

    async def produce_escalate(self, message: EscalateMessage) -> None:
        self.escalated.append(message)

    async def produce_dlq(self, reason: str, raw_payload: object) -> None:
        if self.dlq_error is not None:
            raise self.dlq_error
        self.dlq.append((reason, raw_payload))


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
        if self._fail:
            raise asyncpg.PostgresError("database is full")
        self.rolled_up.append(verdict)

    async def database_size_bytes(self) -> int:
        return 0


class FakeLagSignal:
    def __init__(self) -> None:
        self.published: list[int] = []
        self.errors: list[Exception] = []
        self.closed = False

    async def publish(self, lag: int) -> None:
        if self.errors:
            raise self.errors.pop(0)
        self.published.append(lag)

    async def close(self) -> None:
        self.closed = True


class FakeTier1:
    model_version = "tier1-onnx-fake"

    def infer(self, text: str) -> Tier1Result:
        raise AssertionError("Tier 1 should not be called in these tests")


class FakeBudgetGuard:
    def __init__(self) -> None:
        self.closed = False

    async def decide(self, post_id: str, now=None) -> BudgetDecision:
        raise AssertionError("budget guard should not be consulted in these tests")

    async def close(self) -> None:
        self.closed = True


def _settings(allow_sample_bps: int = 0) -> ClassifierSettings:
    return ClassifierSettings(
        database_url="postgresql://fake/db",
        r2_secret_access_key="fake",
        allow_sample_bps=allow_sample_bps,
    )


def _post_bytes(
    post_uri: str = "at://did:plc:a/app.bsky.feed.post/1", text: str = "hi there"
) -> bytes:
    message = PostsRawMessage(
        id="01a01982-4c32-7782-9857-43f3fff3a7ec",
        post_uri=post_uri,
        author_hash="a" * 32,
        text=text,
        text_normalized=text,
        lang_declared="en",
        lang_declared_raw="en",
        lang_predicted="en",
        lang_confidence=0.9,
        event_time_us=int(time.time() * 1_000_000),
        ingest_time_us=int(time.time() * 1_000_000),
        char_len=len(text),
        has_emoji=False,
        source="live",
    )
    return orjson.dumps(message.model_dump())


def _fixed_result(result):
    async def decide(message, *, lexicons, tier1, budget_guard, settings):
        return result

    return decide


def _fixed_decision(decision: str) -> Verdict:
    return Verdict(
        id="01a01982-4c32-7782-9857-43f3fff3a7ec",
        post_uri="at://did:plc:a/app.bsky.feed.post/1",
        author_hash="a" * 32,
        lang_predicted="en",
        lang_declared="en",
        lang_confidence=0.9,
        decision=decision,
        resolved_tier=0,
        model_version="tier0-lexicon-v1",
        source="live",
        event_time_us=1,
        decided_time_us=2,
        latency_ms=1,
    )


def _build(raw_values: list[bytes | None], allow_sample_bps: int = 0, store_fails: bool = False):
    consumer = FakeConsumer(raw_values)
    producer = FakeProducer()
    store = FakeStore(fail=store_fails)
    budget_guard = FakeBudgetGuard()
    service = ClassifierService(
        settings=_settings(allow_sample_bps),
        consumer=consumer,
        producer=producer,
        store=store,
        tier0_lexicons={},
        tier1=FakeTier1(),
        budget_guard=budget_guard,
        lag_signal=FakeLagSignal(),
    )
    return service, consumer, producer, store, budget_guard


async def test_block_decision_is_produced_and_persisted_as_a_full_row(monkeypatch):
    monkeypatch.setattr(service_module, "decide", _fixed_result(_fixed_decision("BLOCK")))
    service, consumer, producer, store, _ = _build([_post_bytes()])

    await service.run_consume_loop()

    assert len(producer.produced) == 1
    assert producer.produced[0].decision == "BLOCK"
    assert len(store.inserted) == 1
    assert store.inserted[0][1] == "block"
    assert store.rolled_up == []
    assert consumer.commits == 1


async def test_allow_decision_with_zero_sample_rate_goes_to_rollup_only(monkeypatch):
    monkeypatch.setattr(service_module, "decide", _fixed_result(_fixed_decision("ALLOW")))
    service, consumer, producer, store, _ = _build([_post_bytes()], allow_sample_bps=0)

    await service.run_consume_loop()

    assert len(producer.produced) == 1
    assert store.inserted == []
    assert len(store.rolled_up) == 1
    assert consumer.commits == 1


async def test_allow_decision_with_full_sample_rate_is_persisted(monkeypatch):
    monkeypatch.setattr(service_module, "decide", _fixed_result(_fixed_decision("ALLOW")))
    service, consumer, producer, store, _ = _build([_post_bytes()], allow_sample_bps=10_000)

    await service.run_consume_loop()

    assert len(store.inserted) == 1
    assert store.inserted[0][1] == "sample"


def _raising_decide(failing_uri: str):
    async def decide(message, *, lexicons, tier1, budget_guard, settings):
        if message.post_uri == failing_uri:
            raise RuntimeError(f"inference failed on {message.text}")
        return _fixed_decision("ALLOW")

    return decide


BAD_URI = "at://did:plc:bad/app.bsky.feed.post/9"

BAD_RECORDS = [
    pytest.param(f"not valid json {SECRET}".encode(), "JSONDecodeError", id="invalid-json"),
    pytest.param(orjson.dumps({"text": SECRET}), "ValidationError", id="invalid-schema"),
    pytest.param(_post_bytes(post_uri=BAD_URI, text=SECRET), "RuntimeError", id="unexpected"),
    pytest.param(b"\xff\xfe " + SECRET.encode(), "JSONDecodeError", id="invalid-utf8"),
]


@pytest.mark.parametrize(("bad", "error_type"), BAD_RECORDS)
async def test_failed_record_goes_to_dlq_is_committed_and_loop_continues(
    monkeypatch, bad, error_type
):
    monkeypatch.setattr(service_module, "decide", _raising_decide(BAD_URI))
    service, consumer, producer, _store, _ = _build([bad, _post_bytes()])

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


async def test_record_without_a_value_goes_to_dlq_with_null_raw():
    service, consumer, producer, _store, _ = _build([None])

    await service.run_consume_loop()

    assert producer.dlq[0][1]["raw"] is None
    assert consumer.commits == 1


async def test_failed_dlq_write_raises_and_commits_nothing(monkeypatch):
    monkeypatch.setattr(service_module, "decide", _raising_decide(BAD_URI))
    service, consumer, producer, _store, _ = _build(
        [_post_bytes(post_uri=BAD_URI, text=SECRET), _post_bytes()]
    )
    producer.dlq_error = ConnectionError("broker down")

    with pytest.raises(ConnectionError) as raised:
        await service.run_consume_loop()

    assert consumer.commits == 0
    assert producer.produced == []
    # the crash traceback must not chain the handling error, whose message quotes the post
    assert SECRET not in "".join(traceback.format_exception(raised.value))


async def test_nine_failures_in_a_row_are_committed_and_the_tenth_stops_the_loop(monkeypatch):
    monkeypatch.setattr(service_module, "decide", _raising_decide(BAD_URI))
    bad = [_post_bytes(post_uri=BAD_URI, text=SECRET)] * 12
    service, consumer, producer, _store, _ = _build(bad)

    with pytest.raises(TooManyFailures) as raised:
        await service.run_consume_loop()

    assert [payload["offset"] for _reason, payload in producer.dlq] == list(range(9))
    assert consumer.commits == 9
    assert str(raised.value) == "10 records failed in a row, last error type RuntimeError"
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert SECRET not in "".join(traceback.format_exception(raised.value))


async def test_a_handled_record_resets_the_failure_count(monkeypatch):
    monkeypatch.setattr(service_module, "decide", _raising_decide(BAD_URI))
    service, consumer, producer, _store, _ = _build(
        [_post_bytes(post_uri=BAD_URI, text=SECRET)] * 9
        + [_post_bytes()]
        + [_post_bytes(post_uri=BAD_URI, text=SECRET)] * 9
    )

    await service.run_consume_loop()

    assert len(producer.dlq) == 18
    assert consumer.commits == 19


async def test_failed_commit_raises_without_a_dlq_write(monkeypatch):
    monkeypatch.setattr(service_module, "decide", _fixed_result(_fixed_decision("ALLOW")))
    service, consumer, producer, _store, _ = _build([_post_bytes()])
    consumer.commit_error = ConnectionError("broker down")

    with pytest.raises(ConnectionError):
        await service.run_consume_loop()

    assert producer.dlq == []


@pytest.mark.parametrize(("bad", "error_type"), BAD_RECORDS)
async def test_failed_record_log_has_position_and_no_post_content(
    monkeypatch, capsys, bad, error_type
):
    monkeypatch.setattr(service_module, "decide", _raising_decide(BAD_URI))
    service, *_ = _build([bad])
    configure_logging()
    try:
        await service.run_consume_loop()
    finally:
        structlog.reset_defaults()

    output = capsys.readouterr().out
    entry = json.loads(output)
    assert entry["event"] == "classifier_record_handling_failed"
    assert entry["level"] == "error"
    assert (entry["topic"], entry["partition"], entry["offset"]) == (TOPIC, 2, 0)
    assert entry["error_type"] == error_type
    for leaked in (SECRET, BAD_URI, "a" * 32):
        assert leaked not in output


async def test_escalate_message_is_produced_and_skips_verdict_path(monkeypatch):
    escalate = EscalateMessage(
        id="01a01982-4c32-7782-9857-43f3fff3a7ec",
        post_uri="at://did:plc:a/app.bsky.feed.post/1",
        author_hash="a" * 32,
        text="hi there",
        text_normalized="hi there",
        lang_predicted="en",
        lang_declared="en",
        lang_confidence=0.9,
        tier1_score_toxic=0.5,
        tier1_model_version="tier1-onnx-fake",
        source="live",
        event_time_us=1,
        escalated_time_us=2,
    )
    monkeypatch.setattr(service_module, "decide", _fixed_result(escalate))
    service, consumer, producer, store, _ = _build([_post_bytes()])

    await service.run_consume_loop()

    assert producer.escalated == [escalate]
    assert producer.produced == []
    assert store.inserted == []
    assert store.rolled_up == []
    assert consumer.commits == 1


async def test_persist_failure_on_insert_is_routed_to_dlq_and_commits_anyway(monkeypatch):
    monkeypatch.setattr(service_module, "decide", _fixed_result(_fixed_decision("BLOCK")))
    service, consumer, producer, store, _ = _build([_post_bytes()], store_fails=True)

    before = classifier_persist_failures_total.labels(persist_reason="block")._value.get()
    await service.run_consume_loop()
    after = classifier_persist_failures_total.labels(persist_reason="block")._value.get()

    assert store.inserted == []
    assert len(producer.dlq) == 1
    reason, payload = producer.dlq[0]
    assert reason == "persist_failed"
    assert payload["post_uri"] == "at://did:plc:a/app.bsky.feed.post/1"
    assert after == before + 1
    # the point of the fix: a persist failure no longer blocks the commit
    assert consumer.commits == 1


async def test_persist_failure_on_rollup_is_routed_to_dlq_and_commits_anyway(monkeypatch):
    monkeypatch.setattr(service_module, "decide", _fixed_result(_fixed_decision("ALLOW")))
    service, consumer, producer, store, _ = _build(
        [_post_bytes()], allow_sample_bps=0, store_fails=True
    )

    before = classifier_persist_failures_total.labels(persist_reason="rollup")._value.get()
    await service.run_consume_loop()
    after = classifier_persist_failures_total.labels(persist_reason="rollup")._value.get()

    assert store.rolled_up == []
    assert len(producer.dlq) == 1
    assert after == before + 1
    assert consumer.commits == 1


async def test_start_and_stop_wire_through_to_all_collaborators():
    service, consumer, producer, store, budget_guard = _build([])
    await service.start()
    assert service.is_ready() is True
    assert consumer.started and producer.started and store.started

    await service.stop()
    assert service.is_ready() is False
    assert consumer.stopped and producer.stopped and store.stopped
    assert budget_guard.closed
    assert service._lag_signal.closed


async def test_lag_loop_publishes_the_gauge_value_and_survives_a_redis_error(monkeypatch):
    service, consumer, *_ = _build([])
    signal = service._lag_signal
    signal.errors = [RedisConnectionError("unreachable")]
    lags = [500, 700]
    observed: list[float] = []
    sleeps = 0

    async def current_lag() -> int:
        return lags.pop(0)

    async def fake_sleep(seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            observed.append(classifier_consumer_lag._value.get())
        if not lags:
            raise _StopLoop

    consumer.current_lag = current_lag
    monkeypatch.setattr(service_module.asyncio, "sleep", fake_sleep)

    with pytest.raises(_StopLoop):
        await service.run_lag_reporter_loop()

    assert observed == [500, 700]
    assert signal.published == [700]


async def test_each_verdict_is_recorded_once(monkeypatch):
    monkeypatch.setattr(service_module, "decide", _fixed_result(_fixed_decision("BLOCK")))
    service, *_ = _build([_post_bytes()])
    counter = moderation_verdicts_total.labels(decision="BLOCK", tier="0", lang="en", source="live")
    before = counter._value.get()

    await service.run_consume_loop()

    assert counter._value.get() == before + 1


class _StopLoop(Exception):
    pass


async def test_db_size_loop_sets_the_gauge_and_survives_a_failed_query(monkeypatch):
    service, _consumer, _producer, store, _ = _build([])
    results = [1234, asyncpg.PostgresError("unreachable"), 5678]
    observed: list[float] = []
    sleeps: list[float] = []

    async def database_size_bytes() -> int:
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        observed.append(postgres_database_bytes._value.get())
        if not results:
            raise _StopLoop

    store.database_size_bytes = database_size_bytes
    monkeypatch.setattr(service_module.asyncio, "sleep", fake_sleep)

    with pytest.raises(_StopLoop):
        await service.run_db_size_loop()

    assert observed == [1234, 1234, 5678]
    assert sleeps == [3600.0, 3600.0, 3600.0]


class UnreachableRedis:
    async def is_active(self) -> bool:
        raise RedisConnectionError("unreachable")


class ScoringTier1:
    model_version = "tier1-onnx-fake"

    def infer(self, text: str) -> Tier1Result:
        labels = ("toxic", "severe_toxic", "obscene", "threat", "insult", "identity_hate")
        score = 0.55 if "uncertain" in text else 0.01
        return Tier1Result(scores=dict.fromkeys(labels, score), seq_len=10)


async def test_redis_outage_still_gives_every_post_a_verdict():
    uncertain = _post_bytes(text="an uncertain remark about the other team today")
    clear = _post_bytes(text="a perfectly ordinary remark about the weather today")
    records = [uncertain] * 12 + [clear] + [uncertain] * 3
    service, consumer, producer, _store, _ = _build(records)
    service._tier1 = ScoringTier1()
    service._budget_guard = BudgetGuard(None, 10_000, 1000, UnreachableRedis())
    unavailable = classifier_budget_unavailable_total.labels(lang="en")
    sampled_out = classifier_escalation_sampled_out_total.labels(lang="en")
    unavailable_before = unavailable._value.get()
    sampled_out_before = sampled_out._value.get()

    await service.run_consume_loop()

    assert producer.dlq == []
    assert producer.escalated == []
    assert consumer.commits == len(records)
    assert [v.low_confidence for v in producer.produced] == [True] * 12 + [False] + [True] * 3
    assert {v.resolved_tier for v in producer.produced} == {1}
    assert unavailable._value.get() == unavailable_before + 15
    assert sampled_out._value.get() == sampled_out_before


@pytest.mark.parametrize("error", [IllegalStateError("revoked"), AssertionError("revoked")])
async def test_lag_loop_skips_a_tick_when_lag_cannot_be_read(monkeypatch, error):
    service, consumer, *_ = _build([])
    results: list[object] = [error, None, 700]
    observed: list[float] = []
    sleeps = 0

    async def current_lag() -> int | None:
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def fake_sleep(seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            observed.append(classifier_consumer_lag._value.get())
        if not results:
            raise _StopLoop

    consumer.current_lag = current_lag
    classifier_consumer_lag.set(7)
    monkeypatch.setattr(service_module.asyncio, "sleep", fake_sleep)

    with structlog.testing.capture_logs() as logs, pytest.raises(_StopLoop):
        await service.run_lag_reporter_loop()

    assert observed == [7, 7, 700]
    assert service._lag_signal.published == [700]
    assert [(e["log_level"], e["error_type"]) for e in logs] == [("warning", type(error).__name__)]
