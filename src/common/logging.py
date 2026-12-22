import sys
from types import TracebackType
from typing import Any

import structlog
from structlog.typing import EventDict, WrappedLogger


def _frame_locations(tb: TracebackType | None) -> list[dict[str, Any]]:
    """Return file, line and function for each frame of a traceback."""
    frames = []
    while tb is not None:
        code = tb.tb_frame.f_code
        frames.append({"file": code.co_filename, "line": tb.tb_lineno, "function": code.co_name})
        tb = tb.tb_next
    return frames


def _describe_exception(exc: BaseException, seen: set[int]) -> dict[str, Any]:
    """Describe an exception and its chain by type and frame locations only."""
    seen.add(id(exc))
    described: dict[str, Any] = {
        "type": type(exc).__qualname__,
        "frames": _frame_locations(exc.__traceback__),
    }
    cause = exc.__cause__
    if cause is None and not exc.__suppress_context__:
        cause = exc.__context__
    if cause is not None and id(cause) not in seen:
        described["cause"] = _describe_exception(cause, seen)
    return described


def _redact_exception(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """Replace `exc_info` with a description that carries no messages or locals."""
    exc_info = event_dict.pop("exc_info", None)
    if isinstance(exc_info, BaseException):
        exc: BaseException | None = exc_info
    elif isinstance(exc_info, tuple):
        exc = exc_info[1]
    elif exc_info:
        exc = sys.exc_info()[1]
    else:
        exc = None
    if exc is not None:
        event_dict["exception"] = _describe_exception(exc, set())
    return event_dict


def configure_logging() -> None:
    """Configure structlog to emit JSON lines with level, timestamp and redacted exceptions."""
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _redact_exception,
            structlog.processors.JSONRenderer(),
        ]
    )
