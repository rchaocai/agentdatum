"""Answers whose numbers can be traced back to a cell.

A result set can be correct while the sentence describing it is wrong.
The SQL returned 21 orders in one city and 1 in another; the model wrote
"22 orders in total" and added the two numbers in prose. No check on the
statement, the plan, the contract or the dry-plan report can see that
mistake, because the statement was never run with 22 in it. This is F4's
presentation face: the arithmetic happened after the execution truth.

The remedy is structural. Every numeric cell of the returned result set
becomes a claim with a slot, a row, a column and the fingerprint of the
whole result multiset. The answer may reference those slots but may not
introduce a number of its own: the verifier fills the slots, then scans
the rendered sentence — ignoring SQL fences, dates and the spans the
slots filled — and reports every remaining number that is not a declared
assumption literal. Slots are numbered across the whole session, so a
second result set never makes {c1} ambiguous. A model that "obeys a
prompt" is not the guarantee; a final answer that fails verification is
not accepted as a final answer.

What this does not guarantee is semantic correctness. A number copied
from the wrong cell, or mental arithmetic that happens to equal some
other cell, still verifies. The judge in ch24 decides whether the result
set answered the question; this module only decides whether the sentence
stayed on the result set.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from string import Formatter
from typing import Literal

from agentdatum.trace import result_hash

_FENCE = re.compile(r"```.*?```", re.DOTALL)
_DATE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?")
# Markdown ordered-list markers are prose structure, not measurements.
# "1. **了解数据结构**" must not be read as an unsourced claim for 1.
_LIST_MARKER = re.compile(r"(?m)^([ \t>]*)(\d{1,3})[.)](?=\s)")
_NUMBER_TOKEN = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?%?")
_SLOT = re.compile(r"\{([A-Za-z_]\w*)\}")


@dataclass(frozen=True)
class Claim:
    """One numeric cell. `slot` is the only token an answer may use for
    it; `value` is the rendered number; `raw` keeps the engine's spelling
    so an auditor can see that 21.0 and 21 are the same cell."""

    slot: str
    value: str
    raw: str
    row: int
    column: str
    result_hash: str

    def render(self) -> str:
        return (
            f"  {self.slot} = {self.value}  "
            f"← row {self.row} / {self.column} / result {self.result_hash}"
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "slot": self.slot,
            "value": self.value,
            "raw": self.raw,
            "row": self.row,
            "column": self.column,
            "result_hash": self.result_hash,
        }

    @classmethod
    def from_dict(cls, record: Mapping[str, object]) -> Claim:
        return cls(
            str(record["slot"]),
            str(record["value"]),
            str(record["raw"]),
            int(record["row"]),  # type: ignore[arg-type]
            str(record["column"]),
            str(record["result_hash"]),
        )


@dataclass(frozen=True)
class ResultSheet:
    """The structured half of a successful query. The wire text is
    rendered FROM this object, so the numbers the model reads and the
    numbers the verifier checks cannot drift apart."""

    sql: str
    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    display_rows: tuple[str, ...]
    result_hash: str
    claims: tuple[Claim, ...]
    truncated: bool = False

    @classmethod
    def from_rows(
        cls,
        sql: str,
        rows: Sequence[Sequence[object]],
        columns: Sequence[str] | None = None,
        *,
        truncated: bool = False,
        slot_offset: int = 0,
    ) -> ResultSheet:
        typed = tuple(tuple(row) for row in rows)
        names = (
            tuple(columns)
            if columns
            else tuple(f"column_{i}" for i in range(len(typed[0]) if typed else 0))
        )
        fingerprint = result_hash(
            f"{len(typed)} row(s):\n" + "\n".join(repr(row) for row in typed)
        )
        claims: list[Claim] = []
        for r, row in enumerate(typed):
            for c, value in enumerate(row):
                # bool is an int subclass; counting True as the number 1
                # would put a claim on the sheet that no numeric column
                # ever produced.
                if isinstance(value, bool) or not isinstance(
                    value, (int, float, Decimal)
                ):
                    continue
                label = names[c] if c < len(names) else f"column_{c}"
                claims.append(
                    Claim(
                        # A session may run several queries. Numbering from
                        # the ledger's current length keeps every slot
                        # unique; otherwise {c1} would mean two different
                        # cells and an answer could cite the wrong one.
                        f"c{slot_offset + len(claims) + 1}",
                        str(value),
                        repr(value),
                        r,
                        label,
                        fingerprint,
                    )
                )
        return cls(
            sql,
            names,
            tuple(tuple(str(cell) for cell in row) for row in typed),
            tuple(repr(row) for row in typed),
            fingerprint,
            tuple(claims),
            truncated,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "sql": self.sql,
            "columns": list(self.columns),
            "rows": [list(row) for row in self.rows],
            "result_hash": self.result_hash,
            "claims": [claim.to_dict() for claim in self.claims],
            "truncated": self.truncated,
        }

    def render_rows(self) -> str:
        note = "\n(... truncated at row cap)" if self.truncated else ""
        return (
            f"{len(self.display_rows)} row(s):\n" + "\n".join(self.display_rows) + note
        )

    def render_claims(self) -> str:
        lines = [f"[claims] result_hash={self.result_hash} cells={len(self.claims)}"]
        lines.extend(claim.render() for claim in self.claims)
        lines.append(
            "答案里的数字只能写成上面的槽位编号（如 {c1}）；"
            "不要自行相加、换算、取整或补写结果集里没有的数字。"
        )
        return "\n".join(lines)

    def render(self, *, include_claims: bool = True) -> str:
        """The wire form shown to the model. With the grounding gate off
        the claim labels are withheld: the rows already carry the real
        numbers, and a label that says "write {c1}" would contradict the
        ungrounded prompt and leak slot tokens into the answer."""
        rows = self.render_rows()
        return rows + "\n" + self.render_claims() if include_claims else rows


@dataclass(frozen=True)
class UnsourcedNumber:
    """A number (or slot token) the sentence could not account for."""

    token: str
    position: int
    reason: Literal["not_in_result", "unknown_slot", "bare_number"]

    def render(self) -> str:
        label = {
            "not_in_result": "不在本次结果集的数字里",
            "unknown_slot": "引用了不存在的数字槽位",
            "bare_number": "数字没有通过槽位引用（即使结果集里有同样的值）",
        }[self.reason]
        return f"{self.token} @{self.position}: {label}"

    def to_dict(self) -> dict[str, object]:
        return {"token": self.token, "position": self.position, "reason": self.reason}


@dataclass(frozen=True)
class Verification:
    """The verdict at the answer boundary. `rendered` is the deliverable
    text with slots filled; `used` names the claims it actually cited."""

    rendered: str
    used: tuple[str, ...]
    unsourced: tuple[UnsourcedNumber, ...]
    claim_count: int

    @property
    def ok(self) -> bool:
        return not self.unsourced

    def render(self) -> str:
        lines = ["答案里有未溯源的数字，需要重述（不要改写 SQL，也不要重新查询）："]
        lines.extend(f"  - {item.render()}" for item in self.unsourced)
        lines.append(
            "数字只能引用结果集给出的槽位编号（如 {c1}），"
            "或来自已声明的口径假设；不要自行计算、换算或凭空补数。"
        )
        return "\n".join(lines)

    def render_delivered(self) -> str:
        """The terminal deliverable when restatements ran out. The answer
        is not thrown away: it ships with its unsourced numbers named in
        a leading operator note, the same discipline a degradation label
        follows — the checked text follows the note verbatim, so the
        prefix adds a warning without becoming a model claim."""
        tokens = "、".join(dict.fromkeys(item.token for item in self.unsourced))
        return (
            f"（警示：数字 {tokens} 未能溯源到结果集，答案按原样交付，请核对。）\n\n"
            + self.rendered
        )

    def event_payload(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "used": list(self.used),
            "claim_count": self.claim_count,
            "unsourced": [item.to_dict() for item in self.unsourced],
        }


def _decimal(token: str) -> Decimal | None:
    try:
        return Decimal(token.replace(",", "").rstrip("%"))
    except InvalidOperation:
        return None


def _mask(text: str) -> str:
    """Only prose is checked. SQL fences carry literals the model is
    required to echo, ISO dates are identifiers, and ordered-list markers
    are prose structure rather than measurements; blanking them keeps the
    scan positions intact for the report."""
    masked = _FENCE.sub(lambda m: " " * len(m.group()), text)
    masked = _LIST_MARKER.sub(lambda m: " " * len(m.group()), masked)
    return _DATE.sub(lambda m: " " * len(m.group()), masked)


def _render_slots_with_spans(
    text: str, claims: Iterable[Claim]
) -> tuple[str, tuple[str, ...], tuple[str, ...], tuple[tuple[int, int], ...]]:
    """Fill claim slots and report where the filled numbers landed. The
    spans are what let the verifier tell "this number came from a cell"
    apart from "this number happens to equal a cell". Positions shift as
    a slot token becomes a value, so the walk keeps a running offset."""
    by_slot = {claim.slot: claim.value for claim in claims}
    used: list[str] = []
    unknown: list[str] = []
    spans: list[tuple[int, int]] = []
    pieces: list[str] = []
    cursor = 0
    shift = 0
    for match in _SLOT.finditer(text):
        key = match.group(1)
        pieces.append(text[cursor : match.start()])
        if key in by_slot:
            value = by_slot[key]
            used.append(key)
            start = match.start() + shift
            spans.append((start, start + len(value)))
            pieces.append(value)
            shift += len(value) - len(match.group())
        else:
            unknown.append(key)
            pieces.append(match.group())
        cursor = match.end()
    pieces.append(text[cursor:])
    return "".join(pieces), tuple(used), tuple(unknown), tuple(spans)


def render_slots(
    text: str, claims: Iterable[Claim]
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    rendered, used, unknown, _ = _render_slots_with_spans(text, claims)
    return rendered, used, unknown


def render_slots_for_delivery(text: str, claims: Iterable[Claim]) -> str:
    """The ungated answer exit. Known slots are filled from the result
    sheet; unknown ones are dropped, so a deployment that switched the
    verifier off cannot ship a literal `{cN}` to the user. With the gate
    on this cleanup never runs — an unknown slot is a finding there, not
    something to silently hide."""
    rendered, _, unknown, _ = _render_slots_with_spans(text, claims)
    for key in dict.fromkeys(unknown):
        rendered = rendered.replace("{" + key + "}", "")
    return rendered


def verify_claims(
    answer: str,
    claims: Sequence[Claim],
    *,
    allowed_literals: Sequence[str] = (),
) -> Verification:
    """Every number in the prose must have been filled from a claim slot,
    or be a declared assumption literal. Comparison is numeric, not
    textual: a result of 21.0 may be quoted as 21 without being called
    unsourced, while 22 — the sum of two correct cells — has no source at
    all. Matching a claim's VALUE is deliberately not enough: a bare
    number that coincides with a cell is still an untracked claim, and
    the slot discipline is the whole point of this boundary."""
    rendered, used, unknown, spans = _render_slots_with_spans(answer, claims)
    literals = {_decimal(literal) for literal in allowed_literals}
    literals.discard(None)
    claim_values = {_decimal(claim.value) for claim in claims}
    claim_values.discard(None)

    masked = _mask(rendered)
    unsourced: list[UnsourcedNumber] = [
        UnsourcedNumber(f"{{{key}}}", masked.find(f"{{{key}}}"), "unknown_slot")
        for key in unknown
    ]
    for match in _NUMBER_TOKEN.finditer(masked):
        if any(start <= match.start() < end for start, end in spans):
            continue
        token = match.group()
        value = _decimal(token)
        if value is not None and value in literals:
            continue
        reason = "bare_number" if value in claim_values else "not_in_result"
        unsourced.append(UnsourcedNumber(token, match.start(), reason))
    return Verification(rendered, used, tuple(unsourced), len(claims))


class GroundedAnswer:
    """The host's construction face. A template may contain claim slots
    and named literals, but no bare number: shape errors die here, at
    construction, rather than in a sentence that already reached a user."""

    def __init__(
        self,
        template: str,
        claims: Sequence[Claim],
        *,
        literals: Mapping[str, str] | None = None,
    ) -> None:
        self._literals: Mapping[str, str] = literals or {}
        by_slot = {claim.slot: claim.value for claim in claims}
        mapping = {**by_slot, **self._literals}
        names = [
            field for _, field, _, _ in Formatter().parse(template) if field is not None
        ]
        unknown = [name for name in names if name not in mapping]
        if unknown:
            raise ValueError(f"template references unknown slots: {unknown}")
        bare = _mask(_SLOT.sub(" ", template))
        if _NUMBER_TOKEN.search(bare):
            raise ValueError("template contains a bare number; use a claim slot")
        self._literal_numbers = tuple(
            number
            for value in self._literals.values()
            for number in numeric_literals(value)
        )
        self._template = template
        self._mapping = mapping
        self._claims = tuple(claims)

    def render(self) -> str:
        return self._template.format_map(self._mapping)

    def verify(self) -> Verification:
        # Named literals are unfolded here, not by the verifier: they are
        # declared prose whose numbers already sit in the allowlist.
        # Claim slots stay as slots, so the verifier can still tell a
        # cited cell from a bare number with the same spelling.
        text = self._template
        for key, value in self._literals.items():
            text = text.replace("{" + key + "}", value)
        return verify_claims(
            text,
            self._claims,
            allowed_literals=self._literal_numbers,
        )


class GroundingLedger:
    """What the loop knows about result sets in the current session.

    The ledger holds results, not observations: the event log stays the
    single source of truth for what happened, and trace derives its
    guardrail points from those events. A fresh answer() resets it; a
    follow-up keeps it, because a conversation may legitimately cite a
    number established in its previous turn.
    """

    def __init__(self, *, claim_slots_enabled: bool = True) -> None:
        self._sheets: list[ResultSheet] = []
        self._session_id = ""
        # The ledger still records sheets for charts when the verifier is
        # off; only the model-facing slot labels are withheld.
        self.claim_slots_enabled = claim_slots_enabled

    def reset(self, session_id: str) -> None:
        self._session_id = session_id
        self._sheets = []

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def sheets(self) -> tuple[ResultSheet, ...]:
        return tuple(self._sheets)

    @property
    def claims(self) -> tuple[Claim, ...]:
        return tuple(claim for sheet in self._sheets for claim in sheet.claims)

    def next_offset(self) -> int:
        """The slot number a new result set must start from. The tool
        asks before it builds its sheet, so the text it shows the model
        and the claims the ledger records carry the same identifiers."""
        return len(self.claims)

    def record(self, sheet: ResultSheet) -> None:
        self._sheets.append(sheet)

    def verify(
        self, text: str, *, allowed_literals: Sequence[str] = ()
    ) -> Verification:
        return verify_claims(text, self.claims, allowed_literals=allowed_literals)

    def claim_text(self) -> str:
        """The slot list the answer boundary injects when a restatement
        is needed. It is derived from the sheets, not from a prompt."""
        lines = [
            f"可用数字槽位（{len(self.claims)} 个，"
            f"来自 {len(self._sheets)} 个结果集）："
        ]
        lines.extend(claim.render() for claim in self.claims)
        return "\n".join(lines)


def numeric_literals(text: str) -> tuple[str, ...]:
    """Numbers appearing in a declared assumption note. The agent folds
    these from the event log into the verifier's allowlist, so a phrase
    such as "按近 30 天口径" is not reported as an unsourced answer
    number."""
    return tuple(match.group() for match in _NUMBER_TOKEN.finditer(text))


def sheet_to_json(sheet: ResultSheet) -> str:
    """Stable serialisation for a run record: sorted keys, no spaces."""
    return json.dumps(
        sheet.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


__all__ = [
    "Claim",
    "GroundedAnswer",
    "GroundingLedger",
    "ResultSheet",
    "UnsourcedNumber",
    "Verification",
    "numeric_literals",
    "render_slots",
    "render_slots_for_delivery",
    "sheet_to_json",
    "verify_claims",
]
