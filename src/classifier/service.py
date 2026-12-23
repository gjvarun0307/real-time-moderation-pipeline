import asyncio
from pathlib import Path

import orjson
import structlog
from redis.exceptions import RedisError

from classifier.budget_guard import BudgetCounter, BudgetGuard
from classifier.consumer import PostsConsumer
from classifier.decision import decide
from classifier.producer import VerdictProducer
from classifier.tier0.lexicon import Lexicon, load_lexicons
from classifier.tier1.download import fetch_model_artifacts
from classifier.tier1.model import Tier1Model
from common.config import ClassifierSettings
from common.dead_letter import DeadLetters
from common.lag_signal import LagSignal
from common.metrics import (
    classifier_consumer_lag,
    classifier_verdict_latency_seconds,
    classifier_verdicts_total,
    postgres_database_bytes,
    record_verdict,
)
from common.redis_flag import RedisFlag
from common.schemas import EscalateMessage, PostsRawMessage
from common.verdict_store import VerdictStore, save_verdict

logger = structlog.get_logger()

LAG_REPORT_INTERVAL_SECONDS = 10.0
DB_SIZE_REPORT_INTERVAL_SECONDS = 3600.0


class ClassifierService:
    def __init__(
        self,
        settings: ClassifierSettings,
        consumer: PostsConsumer,
        producer: VerdictProducer,
        store: VerdictStore,
        tier0_lexicons: dict[str, Lexicon],
        tier1: Tier1Model,
        budget_guard: BudgetGuard,
        lag_signal: LagSignal,
    ) -> None:
        self._settings = settings
        self._consumer = consumer
        self._producer = producer
        self._dead_letters = DeadLetters(producer, "classifier_record_handling_failed")
        self._store = store
        self._tier0_lexicons = tier0_lexicons
        self._tier1 = tier1
        self._budget_guard = budget_guard
        self._lag_signal = lag_signal
        self._ready = False

    async def start(self) -> None:
        await self._consumer.start()
        await self._producer.start()
        await self._store.start()
        self._ready = True

    async def stop(self) -> None:
        self._ready = False
        await self._consumer.stop()
        await self._producer.stop()
        await self._store.stop()
        await self._budget_guard.close()
        await self._lag_signal.close()

    def is_ready(self) -> bool:
        return self._ready

    async def run_consume_loop(self) -> None:
        async for record in self._consumer.messages():
            failure: Exception | None = None
            try:
                await self._handle_record(record.value)
            except Exception as error:
                failure = error
            # Handled outside the except block so that nothing raised here
            # chains the handling error, whose message can quote the post.
            if failure is None:
                self._dead_letters.succeeded()
            else:
                await self._dead_letters.failed(record, failure)
            await self._consumer.commit()

    async def run_lag_reporter_loop(self) -> None:
        while True:
            await asyncio.sleep(LAG_REPORT_INTERVAL_SECONDS)
            try:
                lag = await self._consumer.current_lag()
            except Exception as error:
                # A rebalance during the read raises; try again next tick.
                logger.warning("classifier_lag_read_failed", error_type=type(error).__name__)
                continue
            if lag is None:
                continue
            classifier_consumer_lag.set(lag)
            try:
                await self._lag_signal.publish(lag)
            except RedisError as error:
                logger.warning("classifier_lag_publish_failed", error_type=type(error).__name__)

    async def run_db_size_loop(self) -> None:
        while True:
            try:
                postgres_database_bytes.set(await self._store.database_size_bytes())
            except Exception:
                logger.exception("classifier_db_size_query_failed")
            await asyncio.sleep(DB_SIZE_REPORT_INTERVAL_SECONDS)

    async def _handle_record(self, raw_value: bytes) -> None:
        message = PostsRawMessage.model_validate(orjson.loads(raw_value))
        result = await decide(
            message,
            lexicons=self._tier0_lexicons,
            tier1=self._tier1,
            budget_guard=self._budget_guard,
            settings=self._settings,
        )

        if isinstance(result, EscalateMessage):
            await self._producer.produce_escalate(result)
            return

        verdict = result
        await self._producer.produce_verdict(verdict)
        classifier_verdicts_total.labels(decision=verdict.decision).inc()
        classifier_verdict_latency_seconds.observe(verdict.latency_ms / 1000)

        record_verdict(verdict)
        await save_verdict(self._store, self._producer, verdict, self._settings.allow_sample_bps)


def build_service(settings: ClassifierSettings) -> ClassifierService:
    tier0_lexicons = load_lexicons(Path(settings.lexicon_dir))

    version_dir = fetch_model_artifacts(
        settings.tier1_version_tag,
        Path(settings.tier1_model_cache_dir),
        settings.r2_secret_access_key,
    )
    tier1 = Tier1Model(
        model_path=version_dir / "model.onnx",
        tokenizer_dir=version_dir / "tokenizer",
        calibration_path=version_dir / "calibration.json",
        max_seq_len=settings.max_seq_len,
        intra_op_threads=settings.onnx_intra_op_threads,
        version_tag=settings.tier1_version_tag,
    )

    budget_counter = BudgetCounter(settings.redis_url, settings.budget_key_prefix)
    overflow_flag = RedisFlag(
        settings.redis_url, settings.overflow_flag_key, settings.overflow_flag_ttl_seconds
    )
    budget_guard = BudgetGuard(
        budget_counter,
        settings.adjudication_sample_bps,
        settings.adjudication_daily_cap,
        overflow_flag,
    )

    return ClassifierService(
        settings=settings,
        consumer=PostsConsumer(
            settings.kafka_bootstrap_servers, settings.posts_raw_topic, settings.consumer_group
        ),
        producer=VerdictProducer(
            settings.kafka_bootstrap_servers,
            settings.verdicts_topic,
            settings.escalate_topic,
            settings.dlq_topic,
        ),
        store=VerdictStore(settings.database_url),
        tier0_lexicons=tier0_lexicons,
        tier1=tier1,
        budget_guard=budget_guard,
        lag_signal=LagSignal(
            settings.redis_url, settings.lag_signal_key, settings.lag_signal_ttl_seconds
        ),
    )
