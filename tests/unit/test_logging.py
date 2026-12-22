import json
from collections.abc import Iterator

import pytest
import structlog

import adjudicator.main
import classifier.main
import classifier.retention
import ingest.main
from common.logging import configure_logging


@pytest.fixture(autouse=True)
def _restore_structlog() -> Iterator[None]:
    yield
    structlog.reset_defaults()


def _render_failure(capsys: pytest.CaptureFixture[str], fail) -> tuple[str, dict]:
    configure_logging()
    try:
        fail()
    except Exception:
        structlog.get_logger().exception("it_failed")
    output = capsys.readouterr().out
    return output, json.loads(output)


def test_output_is_json_with_level_and_timestamp(capsys):
    configure_logging()
    structlog.get_logger().info("something_happened", count=3)
    entry = json.loads(capsys.readouterr().out)
    assert entry["event"] == "something_happened"
    assert entry["level"] == "info"
    assert entry["count"] == 3
    assert entry["timestamp"]


def test_exception_is_rendered_as_type_and_frame_locations(capsys):
    def fail() -> None:
        raise ValueError("boom")

    _output, entry = _render_failure(capsys, fail)
    assert entry["level"] == "error"
    assert entry["exception"]["type"] == "ValueError"
    frame = entry["exception"]["frames"][-1]
    assert set(frame) == {"file", "line", "function"}
    assert frame["file"] == __file__
    assert frame["function"] == "fail"


def test_exception_message_and_locals_are_absent(capsys):
    def fail() -> None:
        local_value = "-".join(["local", "secret"])
        raise ValueError("-".join(["message", "secret"]) + local_value[:0])

    output, _entry = _render_failure(capsys, fail)
    assert "message-secret" not in output
    assert "local-secret" not in output


@pytest.mark.parametrize("explicit", [True, False])
def test_chained_exception_message_is_absent(capsys, explicit):
    def fail() -> None:
        try:
            raise KeyError("-".join(["inner", "secret"]))
        except KeyError as exc:
            if explicit:
                raise RuntimeError("outer-" + "secret") from exc
            raise RuntimeError("outer-" + "secret")  # noqa: B904

    output, entry = _render_failure(capsys, fail)
    assert "inner-secret" not in output
    assert "outer-secret" not in output
    assert entry["exception"]["type"] == "RuntimeError"
    assert entry["exception"]["cause"]["type"] == "KeyError"
    assert entry["exception"]["cause"]["frames"]


def test_suppressed_context_is_not_reported(capsys):
    def fail() -> None:
        try:
            raise KeyError("inner")
        except KeyError:
            raise RuntimeError("outer") from None

    _output, entry = _render_failure(capsys, fail)
    assert "cause" not in entry["exception"]


class _Configured(Exception):
    pass


def _stop_at_configure() -> None:
    raise _Configured


@pytest.mark.parametrize("module", [ingest.main, classifier.main, adjudicator.main])
def test_service_main_configures_logging_first(monkeypatch, module):
    monkeypatch.setattr(module, "configure_logging", _stop_at_configure)
    with pytest.raises(_Configured):
        module.main()


async def test_retention_main_configures_logging_first(monkeypatch):
    monkeypatch.setattr(classifier.retention, "configure_logging", _stop_at_configure)
    with pytest.raises(_Configured):
        await classifier.retention.main()
