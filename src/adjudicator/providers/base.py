"""Common interface and exception hierarchy every LLM provider adapter
implements.
"""

from dataclasses import dataclass
from typing import Protocol

import orjson


class ProviderError(Exception):
    """Base for every error a provider adapter can raise. `status` is the HTTP
    status code, or None if the failure was not an error status."""

    def __init__(self, message: str = "", *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ProviderClientError(ProviderError):
    """4xx other than 429 — a bad request on our side. Never retried,
    never counted against the circuit breaker."""


class ProviderRateLimited(ProviderError):
    """429 — retryable, counts against the circuit breaker."""


class ProviderServerError(ProviderError):
    """5xx, timeout, or connection error — retryable, counts against the
    circuit breaker."""


class ProviderBadResponse(ProviderError):
    """The provider answered, but with no usable text. Not retried and not
    counted against the circuit breaker."""


@dataclass(frozen=True)
class AdjudicationUsage:
    prompt_tokens: int
    completion_tokens: int


@dataclass(frozen=True)
class ProviderResult:
    raw_text: str
    usage: AdjudicationUsage


class AdjudicationProvider(Protocol):
    name: str

    async def complete(self, *, prompt: str, timeout: float) -> ProviderResult: ...


def parse_json_body(body: str) -> object:
    """Decodes a reply body, raising ProviderBadResponse if it is not JSON."""
    try:
        return orjson.loads(body)
    except orjson.JSONDecodeError:
        # Not chained: the decode error carries the body.
        raise ProviderBadResponse("reply body is not valid JSON") from None


def require_text(data: object, path: tuple[str | int, ...]) -> str:
    """Returns the non-empty string at path, a chain of dict keys and list
    indexes, raising ProviderBadResponse that names the first missing step."""
    node = data
    for depth, step in enumerate(path, start=1):
        if isinstance(step, str) and isinstance(node, dict):
            node = node.get(step)
        elif isinstance(step, int) and isinstance(node, list) and step < len(node):
            node = node[step]
        else:
            node = None
        if not node:
            missing = ".".join(str(part) for part in path[:depth])
            raise ProviderBadResponse(f"reply has no {missing}")
    if not isinstance(node, str):
        missing = ".".join(str(part) for part in path)
        raise ProviderBadResponse(f"reply has no text at {missing}")
    return node


def raise_for_status(status: int, body: str) -> None:
    """Maps an HTTP status code to the right ProviderError subclass, if any."""
    if status == 429:
        raise ProviderRateLimited(body, status=status)
    if 500 <= status:
        raise ProviderServerError(f"status={status} body={body}", status=status)
    if 400 <= status < 500:
        raise ProviderClientError(f"status={status} body={body}", status=status)
