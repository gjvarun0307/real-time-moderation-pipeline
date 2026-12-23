from collections.abc import AsyncIterator

from aiokafka import AIOKafkaConsumer
from aiokafka.structs import ConsumerRecord


class PostsConsumer:
    def __init__(self, bootstrap_servers: str, topic: str, group_id: str) -> None:
        self._bootstrap_servers = bootstrap_servers
        self._topic = topic
        self._group_id = group_id
        self._consumer: AIOKafkaConsumer | None = None

    async def start(self) -> None:
        # Same constraint as AIOKafkaProducer: needs a running event loop,
        # so construction happens here rather than in __init__.
        self._consumer = AIOKafkaConsumer(
            self._topic,
            bootstrap_servers=self._bootstrap_servers,
            group_id=self._group_id,
            enable_auto_commit=False,
            auto_offset_reset="earliest",
        )
        await self._consumer.start()

    async def stop(self) -> None:
        if self._consumer is not None:
            await self._consumer.stop()

    async def messages(self) -> AsyncIterator[ConsumerRecord]:
        if self._consumer is None:
            raise RuntimeError("PostsConsumer.start() was never called")
        async for record in self._consumer:
            yield record

    async def commit(self) -> None:
        if self._consumer is None:
            raise RuntimeError("PostsConsumer.start() was never called")
        await self._consumer.commit()

    async def current_lag(self) -> int | None:
        """Summed lag across currently assigned partitions, measured from the
        committed offset, or from the fetch position where nothing has been
        committed yet. None if the lag is not known: nothing is assigned, or an
        assigned partition has no highwater offset yet.

        Reading the committed offset takes a broker round-trip per assigned
        partition, so call this periodically rather than per message.
        """
        if self._consumer is None:
            return None
        assignment = self._consumer.assignment()
        if not assignment:
            return None
        total = 0
        for tp in assignment:
            highwater = self._consumer.highwater(tp)
            offset = await self._consumer.committed(tp)
            if offset is None:
                offset = await self._consumer.position(tp)
            if highwater is None or offset is None:
                return None
            total += max(0, highwater - offset)
        return total
