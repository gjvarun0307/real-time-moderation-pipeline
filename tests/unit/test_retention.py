from datetime import UTC, datetime, timedelta

from classifier import retention as retention_module
from classifier.retention import run_retention
from common.config import RetentionSettings


class FakeConnection:
    def __init__(self) -> None:
        self.closed = False
        self.calls: list[tuple[str, tuple]] = []

    async def execute(self, query, *args):
        self.calls.append((query, args))
        return "DELETE 1"

    async def close(self) -> None:
        self.closed = True


def _settings(**overrides) -> RetentionSettings:
    defaults = {"database_url": "postgresql://fake/db"}
    defaults.update(overrides)
    return RetentionSettings(**defaults)


def test_default_retention_windows():
    settings = _settings()
    assert settings.verdict_retention_days == 7
    assert settings.replay_retention_days == 2
    assert settings.rollup_retention_days == 30


async def test_runs_all_three_deletes_with_configured_intervals(monkeypatch):
    fake_conn = FakeConnection()

    async def fake_connect(url):
        assert url == "postgresql://fake/db"
        return fake_conn

    monkeypatch.setattr(retention_module.asyncpg, "connect", fake_connect)

    results = await run_retention(
        _settings(verdict_retention_days=11, replay_retention_days=3, rollup_retention_days=40)
    )

    assert set(results) == {"old_verdicts_deleted", "old_replay_deleted", "old_rollups_deleted"}
    statements = [" ".join(query.split()) for query, _args in fake_conn.calls]
    assert statements == [
        "DELETE FROM verdicts WHERE decided_time < $1",
        "DELETE FROM verdicts WHERE source = 'replay' AND decided_time < $1",
        "DELETE FROM verdict_rollups WHERE bucket_minute < $1",
    ]
    # cutoffs are bound as datetimes computed in Python, so Postgres never
    # has to infer the parameter's type from SQL-side date arithmetic
    now = datetime.now(UTC)
    cutoffs = [args[0] for _query, args in fake_conn.calls]
    for cutoff, days in zip(cutoffs, [11, 3, 40], strict=True):
        assert isinstance(cutoff, datetime)
        assert abs((now - timedelta(days=days)) - cutoff) < timedelta(seconds=5)


async def test_closes_connection_even_if_a_statement_fails(monkeypatch):
    fake_conn = FakeConnection()

    async def failing_execute(query, *args):
        raise RuntimeError("boom")

    fake_conn.execute = failing_execute

    async def fake_connect(url):
        return fake_conn

    monkeypatch.setattr(retention_module.asyncpg, "connect", fake_connect)

    try:
        await run_retention(_settings())
    except RuntimeError:
        pass

    assert fake_conn.closed is True
