"""Skills: procedures written in text, loaded on demand, executed by
the loop they land in.

The previous chapter's planner wrote its plan as data — the model
decided the steps and code only walked them. A skill is the other
authorship in reach: the author still writes the stages, but as prose
in a SKILL.md file instead of Python, and the executor is the main
loop itself — the model reads the procedure and follows it with the
tools it already has. No new pipeline runs a skill; the mechanism is
one listing and one tool.

Disclosure is progressive because context is priced. Tier one, the
listing: the system prompt carries each skill's name and description,
capped — a description past its ceiling is cut, a listing past the
budget degrades to names only, so a library's worth of skills costs a
listing, never a context. Tier two, the body: it enters only when a
use_skill call pays for it, and an inline body loads once per
conversation — a second call gets a note, not a duplicate. Tier three,
the reference files a body points at: loaded by name, on invoke, never
with the body by default.

Not every procedure belongs in the main context. A skill marked
``mode: fork`` runs its body in a subagent instead — the spawn carries
the procedure, the envelope crosses back, and the skill's cost stays
off the main line on the same terms the chapter's other envelopes
made. Inline skills keep the main loop as executor; fork skills make
it a client.

The guardrails are the load-bearing part of an industrial skill
library. A name the library does not hold is a rejected result that
lists what does exist — a miss the model can correct from, not an
error it must guess around. A reference file the skill does not
declare is refused the same way. And the library itself is validated
at load, to the author: unknown frontmatter keys, a name that
disagrees with its directory, a name that is not kebab-case, an empty
body — each fails loudly at startup, because a typo silently ignored
is a skill that never runs.

What the medium changes is the guarantee, and the honest part is what
it loses. Code could put the database on the far side of a stage
boundary and hand the report only verified rows; prose cannot enforce
anything. The verify stage survives because run_sql still executes the
hypothesis SQL against the database and the body still says to trust
only the rows that come back — execution feedback plus wording instead
of structure. What prose buys is reach: the procedure ships as a file,
loads at run time, and follows the model anywhere the loop runs.

Skills live on the main loop's face only. A subagent spawns from a
registry subset that does not name use_skill, so a skill is
structurally out of a sub's reach — procedures are the main line's to
load, and the subs are the procedure's hands.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from agentdatum.budget import Budget
from agentdatum.messages import ToolRejected
from agentdatum.subagents import SubagentSpawner, render_envelopes
from agentdatum.tools import ToolSpec, schema_from_hints

SKILL_FILE = "SKILL.md"
REFERENCE_DIR = "references"

# The frontmatter this library understands. An unknown key is an
# error, not a ignore: `descrption:` must fail at startup, not ship a
# skill with no description.
ALLOWED_KEYS = frozenset(
    {"name", "description", "when_to_use", "argument_hint", "mode"}
)

# Listing economics, same numbers the reference implementations chose:
# a description pays its way up to the cap, and the whole listing pays
# up to the budget before it degrades to names only.
DESCRIPTION_CAP = 250
LISTING_BUDGET = 8000

SkillMode = Literal["inline", "fork"]
_KEBAB = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")

LISTING_HEADER = (
    "可用技能（use_skill 工具按名加载；此处只列名称与用途，正文在调用时才进入上下文）："
)

USE_SKILL_DESCRIPTION = (
    "按名加载一个技能的正文程序并按其执行；技能清单在系统提示里，"
    "技能名须与清单一致。技能是流程指引，不引入新工具：正文进入上下文后"
    "用既有工具完成其各阶段；标注 fork 的技能在子代理内执行，主线收结果包。"
    "args 传入则替换正文中的 $ARGUMENTS；references 按名附带技能的参考文件。"
)


class SkillError(Exception):
    """A skill directory that cannot become a Skill. Raised at load
    time, to the author — a malformed file is an authoring bug, not a
    model turn's mistake, so it never rides the tool face."""


@dataclass(frozen=True)
class Skill:
    """One procedure: a name to call it by, a description that says
    what it is for, and the body the model executes. The optional
    fields feed the listing (when_to_use, argument_hint), the execution
    lane (mode), and the third disclosure tier (reference file stems).
    path keeps the directory for audit and for reading references on
    invoke."""

    name: str
    description: str
    body: str
    when_to_use: str | None = None
    argument_hint: str | None = None
    mode: SkillMode = "inline"
    references: tuple[str, ...] = ()
    path: Path | None = None


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _parse_frontmatter(text: str, path: Path) -> tuple[dict[str, str], str]:
    """Scalar fields between two `---` markers, body after the second.

    A value may fold over indented continuation lines; a value may be
    quoted. The grammar stays a subset because the schema is closed —
    lists, nesting, and anchors are all refuse-the-file territory.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillError(f"{path}: 缺少 frontmatter（首行须为 ---）")
    parts: dict[str, list[str]] = {}
    last_key: str | None = None
    for i, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            fields = {k: _unquote(" ".join(v)) for k, v in parts.items()}
            return fields, "\n".join(lines[i + 1 :]).strip()
        if last_key is not None and line[:1] in (" ", "\t") and line.strip():
            parts[last_key].append(line.strip())
            continue
        key, sep, value = line.partition(":")
        if not sep:
            raise SkillError(
                f"{path}: frontmatter 第 {i + 1} 行无法解析（应为 `键: 值`）：{line!r}"
            )
        last_key = key.strip()
        parts.setdefault(last_key, []).append(value.strip())
    raise SkillError(f"{path}: frontmatter 未闭合（缺第二个 ---）")


def load_skills(root: Path) -> tuple[Skill, ...]:
    """Every skill under root, one per `<name>/SKILL.md`, validated.

    The checks are the author's door: unknown frontmatter keys (a
    typo'd field must not silently vanish), name equal to its
    directory (which also makes duplicate names structurally
    impossible — two directories cannot share one name), kebab-case
    names (the listing is a name-indexed surface), non-empty
    description and body. Skills sort by name so the listing is a fact
    of the directory, not of the filesystem's mood.
    """
    if not root.is_dir():
        raise SkillError(f"技能目录不存在：{root}")
    skills: list[Skill] = []
    for path in sorted(root.glob(f"*/{SKILL_FILE}")):
        fields, body = _parse_frontmatter(path.read_text(encoding="utf-8"), path)
        unknown = sorted(set(fields) - ALLOWED_KEYS)
        if unknown:
            raise SkillError(
                f"{path}: 未知 frontmatter 键 {unknown}；"
                f"允许的键：{'、'.join(sorted(ALLOWED_KEYS))}"
            )
        directory = path.parent
        name = fields.get("name", "")
        if not name:
            raise SkillError(f"{path}: frontmatter 缺少 name")
        if name != directory.name:
            raise SkillError(
                f"{path}: name {name!r} 与目录名 {directory.name!r} 不一致"
            )
        if not _KEBAB.fullmatch(name):
            raise SkillError(f"{path}: 技能名 {name!r} 须为 kebab-case")
        if not fields.get("description"):
            raise SkillError(f"{path}: frontmatter 缺少 description")
        if not body:
            raise SkillError(f"{path}: 正文为空")
        mode = fields.get("mode", "inline")
        if mode not in ("inline", "fork"):
            raise SkillError(f"{path}: mode 须为 inline 或 fork，收到 {mode!r}")
        references = tuple(
            sorted(p.stem for p in directory.glob(f"{REFERENCE_DIR}/*.md"))
        )
        skills.append(
            Skill(
                name,
                fields["description"],
                body,
                when_to_use=fields.get("when_to_use") or None,
                argument_hint=fields.get("argument_hint") or None,
                mode=mode,  # type: ignore[arg-type]
                references=references,
                path=directory,
            )
        )
    return tuple(sorted(skills, key=lambda s: s.name))


def skill_listing(skills: Sequence[Skill], *, budget: int = LISTING_BUDGET) -> str:
    """Tier one of progressive disclosure: one line per skill with
    everything a model needs to decide a skill applies — name,
    description (capped), when to use, argument hint, execution lane,
    reference count — and nothing it would need the body for. Past the
    total budget the listing degrades to names only: the index stays
    affordable no matter how large the library grows."""
    lines = [LISTING_HEADER]
    for skill in skills:
        description = skill.description
        if len(description) > DESCRIPTION_CAP:
            description = description[: DESCRIPTION_CAP - 1] + "…"
        line = f"- {skill.name}: {description}"
        if skill.when_to_use:
            line += f"——{skill.when_to_use}"
        if skill.argument_hint:
            line += f"（参数：{skill.argument_hint}）"
        if skill.mode == "fork":
            line += "（fork：在子代理内执行）"
        if skill.references:
            line += f"；参考文件 {len(skill.references)} 个："
            line += "、".join(skill.references)
        lines.append(line)
    listing = "\n".join(lines)
    if len(listing) <= budget:
        return listing
    return "\n".join([LISTING_HEADER, *(f"- {s.name}" for s in skills)])


def make_use_skill_tool(
    skills: Sequence[Skill],
    *,
    spawner: SubagentSpawner | None = None,
    sub_budget: Budget | None = None,
    sid_prefix: str = "skillsub.",
    qid_prefix: str | None = None,
) -> tuple[ToolSpec, Callable]:
    """The loading door as one tool on the main loop's face.

    An inline skill returns its body — tier two, paid for by this
    call, loaded once per conversation; a second call gets a note
    instead of a duplicate, except that a reference file the context
    has not seen still crosses on its own. A fork skill runs its body
    in a subagent and returns the rendered envelope: the procedure's
    whole cost stays in the sub's session, and provenance (stop
    status, self-reported confidence) crosses with it. Reference
    files are tier three: named on invoke, appended under their own
    headings, never riding along by default.

    A body is plain procedure text: it names capabilities ("查看表结构"),
    never one deployment's tool spellings — choosing which face tool
    fulfils each step is the loop's job, which is what keeps a skill
    portable across profiles and deployments. A name the library does
    not hold, or a reference the skill does not declare, is a
    ToolRejected — a failing result the model can correct from, listing
    what does exist. A fork skill without a spawner wired is a caller
    bug, not a model turn: it raises here, at wiring time.
    """
    if any(s.mode == "fork" for s in skills) and spawner is None:
        raise ValueError(
            "技能库含 mode: fork 的技能，必须给 spawner（fork 技能在子代理内执行）"
        )
    index = {s.name: s for s in skills}
    loaded: set[str] = set()
    injected: dict[str, set[str]] = {}
    seq = 0

    def use_skill(
        skill: str, args: str | None = None, references: list[str] | None = None
    ) -> str:
        nonlocal seq
        target = index.get(skill)
        if target is None:
            raise ToolRejected(
                f"没有名为 {skill!r} 的技能",
                f"可用技能：{'、'.join(sorted(index)) or '（无）'}；"
                "技能名以清单为准，未列出的名字不可调用",
            )
        if target.mode == "fork":
            assert spawner is not None  # checked at wiring time
            seq += 1
            goal = target.body
            if args is not None:
                goal = goal.replace("$ARGUMENTS", args)
            envelope = spawner.spawn(
                goal,
                budget=sub_budget,
                session_id=f"{sid_prefix}{seq:02d}",
                qid=f"{qid_prefix}.g{seq}" if qid_prefix else None,
            ).run()
            return render_envelopes((envelope,))
        # Reference names are checked before the dedup note: an unknown
        # name is a rejection whichever turn asks, and a reference the
        # context has not seen yet still crosses even when the body
        # already has.
        fresh: list[str] = []
        if references:
            unknown = [r for r in references if r not in target.references]
            if unknown:
                raise ToolRejected(
                    f"技能 {skill!r} 没有参考文件：{'、'.join(unknown)}",
                    f"可用参考文件：{'、'.join(target.references) or '（无）'}",
                )
            seen_refs = injected.setdefault(skill, set())
            fresh = [r for r in references if r not in seen_refs]
            seen_refs.update(fresh)
        if skill in loaded and not fresh:
            return (
                f"技能 {skill!r} 的正文已在上下文中，按其继续执行即可，无需重复加载。"
            )
        blocks = [
            f"# 参考文件：{name}\n\n"
            + (target.path / REFERENCE_DIR / f"{name}.md")
            .read_text(encoding="utf-8")
            .strip()
            for name in fresh
        ]
        if skill in loaded:
            return "\n\n".join(blocks)
        loaded.add(skill)
        body = target.body if args is None else target.body.replace("$ARGUMENTS", args)
        if blocks:
            body += "\n\n" + "\n\n".join(blocks)
        return body

    spec = ToolSpec(
        name="use_skill",
        description=USE_SKILL_DESCRIPTION,
        input_schema=schema_from_hints(
            use_skill,
            descriptions={
                "skill": {"description": "技能名，与系统提示里的清单一致"},
                "args": {"description": "可选；传入则替换正文中的 $ARGUMENTS 占位符"},
                "references": {
                    "description": "可选；按名附带技能的参考文件（清单中列出的名字）"
                },
            },
        ),
    )
    return spec, use_skill


__all__ = [
    "ALLOWED_KEYS",
    "DESCRIPTION_CAP",
    "LISTING_BUDGET",
    "LISTING_HEADER",
    "SKILL_FILE",
    "REFERENCE_DIR",
    "Skill",
    "SkillError",
    "SkillMode",
    "USE_SKILL_DESCRIPTION",
    "load_skills",
    "make_use_skill_tool",
    "skill_listing",
]
