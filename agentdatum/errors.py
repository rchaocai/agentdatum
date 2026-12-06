"""Error classes, retry policy, and one classification rule.

An exception reaching the loop means different things depending on
where it came from. Three destinations exist: fatal (stop the run —
going on is worse than stopping), retryable (the same turn is worth
asking for again after a pause), and observable (the fact is fed back
for whoever reads the context next — usually the model). Collapsing
the three into one "catch and continue" welds the brake to the
accelerator.

Retries are deliberately bounded and live at the model adapter's HTTP
boundary, not in the loop body: the loop sees a successful reply or the
final failure, and retry waits do not consume agent turns. The policy
follows the usual production shape — exponential backoff with full
jitter, `Retry-After` honored when the server sends it, and a hard cap
on both attempts and delay.
"""

from __future__ import annotations

import email.utils
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TypeVar

import duckdb
import httpx

T = TypeVar("T")

MAX_RETRIES = 3
BACKOFF_BASE = 0.5  # seconds
MAX_DELAY = 30.0  # seconds

# 408 request timeout, 409 conflict, 429 throttling, 5xx server-side
# failures, 529 overloaded (used by Anthropic and compatible relays).
RETRYABLE_STATUS = frozenset({408, 409, 429, 500, 502, 503, 504, 529})


class AgentError(Exception):
    """Base class for errors the loop has a policy for."""


class FatalError(AgentError):
    """Continuing is pointless or unsafe: lost infrastructure, no budget
    left worth spending, cancelled work."""


class RetryableError(AgentError):
    """The same attempt is worth repeating after a pause: transport
    resets, timeouts, throttling, transient server failures."""


class ObservableError(AgentError):
    """The failure is information: malformed output, a handler bug.
    Feed it back as an observation instead of stopping."""


class IllegalTransitionError(AgentError):
    """A lifecycle transition the transition table does not allow."""


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded retry settings.

    `max_retries` counts retries after the first attempt. `base_delay`
    is the first backoff bound; each later attempt doubles it until
    `max_delay`. `jitter` uses full jitter: a uniform draw from zero to
    the bound, which keeps clients from retrying in lockstep.
    """

    max_retries: int = MAX_RETRIES
    base_delay: float = BACKOFF_BASE
    max_delay: float = MAX_DELAY
    jitter: bool = True

    def __post_init__(self) -> None:
        if self.max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        if self.base_delay < 0 or self.max_delay < 0:
            raise ValueError("delays must be non-negative")
        if self.max_delay < self.base_delay:
            raise ValueError("max_delay must be at least base_delay")


def classify_exception(exc: BaseException) -> type[AgentError]:
    """Map an exception to the loop's policy for it.

    Cancellation is not an error class — it has its own path — but it
    must never fall through to "observable", so it classifies fatal.
    The rule reads the exception's type and, for HTTP responses, its
    status code; it never inspects mutable state.
    """
    if isinstance(exc, KeyboardInterrupt):
        return FatalError
    if isinstance(exc, duckdb.ConnectionException):
        return FatalError  # the database handle is gone; more turns buy nothing
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in RETRYABLE_STATUS:
            return RetryableError
        # Other 3xx/4xx responses are contract errors: redirects that
        # raise, credentials, malformed payloads, wrong model, missing
        # permissions. Repeating the request cannot change the answer.
        if 300 <= status < 500:
            return FatalError
        return RetryableError
    if isinstance(exc, httpx.TransportError):
        return RetryableError  # connect/read/timeout/protocol failures
    return ObservableError


def retry_after_seconds(
    exc: BaseException, *, now: datetime | None = None
) -> float | None:
    """Read `Retry-After` as seconds or an HTTP date.

    Returns None when the response carries no usable header. Negative
    values are clamped to zero; the caller still applies the policy cap.
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    raw = exc.response.headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    return max(0.0, (parsed - current).total_seconds())


def backoff_delay(
    attempt: int,
    *,
    policy: RetryPolicy | None = None,
    retry_after: float | None = None,
    rng: Callable[[], float] = random.random,
) -> float:
    """Delay before retry number `attempt` (1-based).

    `Retry-After` wins when present, because the server knows when it
    can accept traffic again. Otherwise the exponential bound doubles
    per attempt, and full jitter draws uniformly below that bound. Both
    paths are capped by `policy.max_delay`.
    """
    policy = policy or RetryPolicy()
    if attempt < 1:
        raise ValueError("attempt must be at least 1")
    if retry_after is not None:
        return min(policy.max_delay, max(0.0, retry_after))
    bound = min(policy.max_delay, policy.base_delay * 2 ** (attempt - 1))
    return rng() * bound if policy.jitter else bound


def call_with_retry(
    fn: Callable[[], T],
    *,
    policy: RetryPolicy | None = None,
    sleep: Callable[[float], None] = time.sleep,
    rng: Callable[[], float] = random.random,
    on_retry: Callable[[int, float, BaseException], None] | None = None,
) -> T:
    """Call `fn`, retrying retryable failures within the policy.

    Retries are for transport-shaped faults and transient HTTP statuses
    only. Fatal and observable failures raise on the first attempt:
    retrying those spends budget without a chance of winning.
    Cancellation (`KeyboardInterrupt`) passes through untouched.
    Exhausting the retries re-raises the last exception; mapping that
    into a stop decision remains the caller's job.
    """
    policy = policy or RetryPolicy()
    attempts = policy.max_retries + 1
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            if attempt >= attempts or not issubclass(
                classify_exception(exc), RetryableError
            ):
                raise
            delay = backoff_delay(
                attempt,
                policy=policy,
                retry_after=retry_after_seconds(exc),
                rng=rng,
            )
            if on_retry is not None:
                on_retry(attempt, delay, exc)
            sleep(delay)
    raise AssertionError("retry loop must return or raise")
