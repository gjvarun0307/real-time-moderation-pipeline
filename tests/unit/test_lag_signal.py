import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from common import lag_signal as lag_signal_module
from common.config import ClassifierSettings, IngestSettings
from common.lag_signal import LagSignal
from common.redis_flag import REDIS_TIMEOUT_SECONDS


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.expiries: dict[str, int] = {}
        self.error: Exception | None = None
        self.closed = False

    async def set(self, key: str, value: int, ex: int) -> None:
        if self.error:
            raise self.error
        self.values[key] = str(value)
        self.expiries[key] = ex

    async def get(self, key: str) -> str | None:
        if self.error:
            raise self.error
        return self.values.get(key)

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def fake_redis(monkeypatch) -> tuple[FakeRedis, dict]:
    fake = FakeRedis()
    kwargs: dict = {}

    def from_url(_url: str, **options: object) -> FakeRedis:
        kwargs.update(options)
        return fake

    monkeypatch.setattr(lag_signal_module.redis, "from_url", from_url)
    return fake, kwargs


def _signal() -> LagSignal:
    return LagSignal("redis://fake", "classifier:lag", 30.0)


async def test_published_lag_is_read_back_with_an_expiry(fake_redis):
    fake, _ = fake_redis
    signal = _signal()
    await signal.publish(1234)
    assert fake.expiries == {"classifier:lag": 30}
    assert await signal.read() == 1234


@pytest.mark.parametrize("stored", [None, "", "not-a-number", "1.5"])
async def test_missing_or_non_integer_value_reads_as_none(fake_redis, stored):
    fake, _ = fake_redis
    if stored is not None:
        fake.values["classifier:lag"] = stored
    assert await _signal().read() is None


async def test_redis_errors_propagate(fake_redis):
    fake, _ = fake_redis
    fake.error = RedisConnectionError("unreachable")
    with pytest.raises(RedisConnectionError):
        await _signal().publish(1)
    with pytest.raises(RedisConnectionError):
        await _signal().read()


async def test_client_has_timeouts_and_is_closed(fake_redis):
    fake, kwargs = fake_redis
    await _signal().close()
    assert kwargs["socket_timeout"] == REDIS_TIMEOUT_SECONDS
    assert kwargs["socket_connect_timeout"] == REDIS_TIMEOUT_SECONDS
    assert fake.closed


def test_classifier_and_ingest_defaults_match():
    ingest = IngestSettings(author_hash_salt="test-salt")
    classifier = ClassifierSettings(database_url="postgresql://fake", r2_secret_access_key="x")
    assert ingest.lag_signal_key == classifier.lag_signal_key == "classifier:lag"
    assert ingest.lag_signal_ttl_seconds == classifier.lag_signal_ttl_seconds == 30.0
