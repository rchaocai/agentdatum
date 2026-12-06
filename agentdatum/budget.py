"""The budget: four ceilings, one graceful stop.

Turns bound behavior, tokens bound money, tool calls bound side
effects, wall clock bounds the user's patience — four dimensions
because runaway loops fail in four different shapes, and a budget that
only knows one of them is a budget the others walk through.

Two responses, not one: at 80% of any dimension the meter raises a
warning (an event, visible before the pain arrives); at 100% the run
stops at the next event boundary through the same graceful path a
cancel takes — the accounting is complete because the stop is ordinary
business, not an exception. Token counts for scripted runs are
estimated at four characters per token; the estimate undercounts
Chinese text, which is stated where it is used.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from agentdatum.model import Usage

WARNING_FRACTION = 0.8
CHARS_PER_TOKEN = 4

Dimension = str  # "turns" | "tokens" | "tool_calls" | "wall_clock"


@dataclass(frozen=True)
class Budget:
    """The four ceilings. Frozen: a budget changed mid-run is two
    budgets, and only one of them was approved."""

    max_turns: int = 8
    max_tokens: int = 4000
    max_tool_calls: int = 16
    wall_clock_s: float = 60.0


# One model turn cannot be allowed to spend a whole session's allowance,
# and the gateway has its own per-response ceiling. Keep that ceiling a
# named constant instead of a literal in a caller: the run budget decides
# how much of it a turn may use.
DEFAULT_TURN_OUTPUT_CEILING = 8192


def turn_output_cap(budget: Budget, remaining: int | None = None) -> int:
    """Generation cap for one model turn.

    Bounded by the gateway ceiling and by what the session budget still
    has left, so a small budget cannot silently borrow a large per-turn
    allowance and a nearly-spent session tightens its last turns.
    """
    room = budget.max_tokens if remaining is None else max(0, remaining)
    return max(1, min(DEFAULT_TURN_OUTPUT_CEILING, room, budget.max_tokens))


def configured_turn_output_cap(cfg: dict) -> int:
    """Fallback cap for callers with no session budget (planning,
    compaction, the judge). `max_tokens` in the local config overrides it;
    otherwise the ceiling is the same one a budgeted turn is capped by.
    """
    raw = cfg.get("max_tokens")
    if raw is None:
        return DEFAULT_TURN_OUTPUT_CEILING
    try:
        return max(1, int(raw))
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"model config max_tokens must be an int, got {raw!r}"
        ) from exc


# Console-selectable run budgets. The label is the token ceiling; the
# other three ceilings are scaled with it so a large run has room to
# explore, not just a larger number to run out of on turn 9. A preset is
# a ceiling, never an obligation: a short answer still stops at its own
# sentence, not at the number on the dial.
CONTEXT_PRESETS: dict[str, Budget] = {
    "100k": Budget(
        max_turns=24, max_tokens=100_000, max_tool_calls=48, wall_clock_s=600
    ),
    "300k": Budget(
        max_turns=40, max_tokens=300_000, max_tool_calls=80, wall_clock_s=900
    ),
    "600k": Budget(
        max_turns=60, max_tokens=600_000, max_tool_calls=120, wall_clock_s=1200
    ),
}
DEFAULT_CONTEXT = "300k"


def budget_for_context(name: str | None, default: Budget) -> Budget:
    """Resolve a console preset against the profile's own default.

    An unknown or absent name keeps the profile budget untouched: a
    caller cannot smuggle an arbitrary ceiling past the preset table by
    naming it, and a profile authored with tighter limits stays tight
    for clients that never sent a dial.
    """
    return CONTEXT_PRESETS.get(name or "", default)


@dataclass(frozen=True)
class DimensionUsage:
    dimension: Dimension
    used: float
    limit: float

    @property
    def ratio(self) -> float:
        return self.used / self.limit if self.limit else 0.0

    def payload(self) -> dict:
        return {
            "dimension": self.dimension,
            "used": round(self.used, 1),
            "limit": self.limit,
        }


class BudgetMeter:
    """The accountant. It counts, compares, and reports — it never
    stops anything itself; stopping is the loop's job at an event
    boundary. Totals can be rebuilt from the log (turns, tokens,
    tool_calls, warned dimensions all live in events), so a resumed
    run continues under the budget it started with."""

    def __init__(
        self,
        budget: Budget,
        *,
        turns: int = 0,
        tokens: int = 0,
        tool_calls: int = 0,
        warned: tuple[str, ...] = (),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.budget = budget
        self.turns = turns
        self.tokens = tokens
        self.tool_calls = tool_calls
        self.warned: set[str] = set(warned)
        self._clock = clock
        self._start = clock()

    def account_turn(
        self,
        *,
        usage: Usage | None = None,
        request_chars: int = 0,
        reply_chars: int = 0,
    ) -> None:
        """Count one model turn. Real usage wins when the model reports
        it; otherwise four characters per token, an English rule of
        thumb that undercounts Chinese — an estimate, labeled as one."""
        self.turns += 1
        if usage is not None:
            self.tokens += usage.input_tokens + usage.output_tokens
        else:
            self.tokens += (request_chars + reply_chars) // CHARS_PER_TOKEN

    def account_compaction(
        self,
        *,
        usage: Usage | None = None,
        request_chars: int = 0,
        reply_chars: int = 0,
    ) -> None:
        """Count one compaction call's spend. Tokens only: the summary is
        housekeeping, not a loop turn — charging a turn for it would
        punish long sessions exactly when they are being trimmed."""
        if usage is not None:
            self.tokens += usage.input_tokens + usage.output_tokens
        else:
            self.tokens += (request_chars + reply_chars) // CHARS_PER_TOKEN

    def account_tool_call(self) -> None:
        self.tool_calls += 1

    def elapsed_s(self) -> float:
        # Wall time restarts on resume: monotonic clocks are not
        # comparable across processes, so a resumed run gets a fresh
        # clock and the book says so.
        return self._clock() - self._start

    def usage(self) -> list[DimensionUsage]:
        limits = {
            "turns": self.budget.max_turns,
            "tokens": self.budget.max_tokens,
            "tool_calls": self.budget.max_tool_calls,
            "wall_clock": self.budget.wall_clock_s,
        }
        used = {
            "turns": self.turns,
            "tokens": self.tokens,
            "tool_calls": self.tool_calls,
            "wall_clock": self.elapsed_s(),
        }
        return [DimensionUsage(dim, used[dim], limits[dim]) for dim in limits]

    def take_warnings(self) -> list[DimensionUsage]:
        """Dimensions at or past the warning line, first crossing only.

        Marking on take (not on write) is safe because the caller writes
        the event immediately — the meter and the log append in the same
        synchronous path.
        """
        fresh = [
            u
            for u in self.usage()
            if u.dimension not in self.warned and u.ratio >= WARNING_FRACTION
        ]
        self.warned.update(u.dimension for u in fresh)
        return fresh

    def exceeded(self) -> DimensionUsage | None:
        """The first non-turn dimension at its limit.

        Turns is excluded: hitting the turn limit already has a stop
        reason — max_turns, in the log since ch04 — and keeps it. The
        other three report as budget_exceeded with their dimension.
        """
        for u in self.usage():
            if u.dimension == "turns":
                continue
            if u.used >= u.limit:
                return u
        return None
