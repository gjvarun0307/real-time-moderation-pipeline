import time
from types import SimpleNamespace

import asyncpg
import orjson
import pytest

from classifier import service as service_module
from classifier.budget_guard import BudgetDecision
from classifier.service import ClassifierService
from classifier.tier1.model import Tier1Result
from common.config import ClassifierSettings
from common.metrics import (
    classifier_persist_failures_total,
    moderation_verdicts_total,
    postgres_database_bytes,
)
from common.schemas import EscalateMessage, PostsRawMessage, Verdict


class FakeConsumer:
    def __init__(self, raw_values: list[bytes]) -> None:
        self._raw_values = raw_values
        self.commits = 0
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def messages(self):
        for value in self._raw_values:
            yield SimpleNamespace(value=value)

    async def commit(self) -> None:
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

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def produce_verdict(self, verdict: Verdict) -> None:
        self.produced.append(verdict)

    async def produce_escalate(self, message: EscalateMessage) -> None:
        self.escalated.append(message)

    async def produce_dlq(self, reason: str, raw_payload: object) -> None:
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


def _build(raw_values: list[bytes], allow_sample_bps: int = 0, store_fails: bool = False):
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


async def test_malformed_record_is_skipped_without_committing_or_stopping_the_loop(monkeypatch):
    monkeypatch.setattr(service_module, "decide", _fixed_result(_fixed_decision("ALLOW")))
    service, consumer, producer, store, _ = _build(
        [b"not valid json {{{", _post_bytes(post_uri="at://did:plc:b/app.bsky.feed.post/2")]
    )

    await service.run_consume_loop()

    # only the second, valid record was handled and committed
    assert len(producer.produced) == 1
    assert consumer.commits == 1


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
