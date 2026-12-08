"""Document-flow LLM calls: drafting, revising, discussing, and intake."""

from dataclasses import dataclass, field
from typing import Any

from lcf.engine.view import DocumentView
from lcf.llm.calls._helpers import (
    _complete_json,
    _complete_text,
    _fits,
    _fraction,
    _has_material,
    _in_spec_order,
    _material,
    _render,
    _requirement_targets,
    _runtime_data,
    _section_context,
    _sections_overview,
    _tidy,
    _upstream,
)
from lcf.llm.provider import Completion
from lcf.llm.provider import prompt as prompt_text
from lcf.llm.quoting import contains_verbatim, quoted_from
from lcf.llm.schemas import (
    draft_response_schema,
    mapping_schema,
    nowhere_key,
    prefill_schema,
    revise_response_schema,
)
from lcf.spec.models import Block, DocTypeSpec, Section


@dataclass
class Gap:
    question: str
    why: str


@dataclass
class BlockDraft:
    block_key: str
    value: Any
    gaps: list[Gap] = field(default_factory=list)
    confidence: float = 0.0
    based_on: list[str] = field(default_factory=list)
    completion: Completion | None = None

    @property
    def has_content(self) -> bool:
        if isinstance(self.value, str):
            return bool(self.value.strip())
        if isinstance(self.value, dict):
            return any(str(v).strip() for v in self.value.values())
        return bool(self.value)


def draft_system_message(section: Section, block: Block, style: str) -> str:
    """Everything the assistant is told about a block before it sees a document.

    Split out from `draft_block` so the rule builder can read it (DESIGN §5.8
    promises exactly this) without a second function assembling a second, subtly
    different version of it. What is missing here is only the runtime half — the
    author's answers and the content so far — which does not exist until there is
    a document.
    """
    return "\n\n".join(
        [
            prompt_text("draft_block"),  # 1. task frame — ours, fixed
            "## How to write\n\n" + style,  # 2. resolved style
            _section_context(section, block),  # 3. section spec
            _requirement_targets(section, block),  # 4. the checks, as targets
            # 5. exemplars would go here once there is accepted content to harvest
            prompt_text("never_invent"),  # 8. composed last, so nothing softens it
        ]
    )


async def draft_block(view: DocumentView, section: Section, block: Block, style: str) -> BlockDraft:
    """Draft one block from the confirmed answers and surrounding content."""
    system = draft_system_message(section, block, style)
    user = _runtime_data(view, section, block)  # 6. answers and current content

    completion = await _complete_json(
        system,
        user,
        # A table's `min_rows` is only a grammatical floor when there is material
        # to fill the rows from; asked for three rows about nothing, the model can
        # neither comply nor refuse, and hangs (`block_value_schema`).
        draft_response_schema(block, floor=_has_material(view, section)),
        schema_name=f"draft_{block.key}",
        purpose="draft_block",
        # The draft and the gaps are the answer, and both come first in the
        # schema for that reason. These two are commentary on it, so a generation
        # that padded once it had written the answer is closed off rather than
        # paid for twice (`provider._closed_at_root`).
        optional=("confidence", "based_on"),
    )
    data = completion.data
    return BlockDraft(
        block_key=block.key,
        value=_tidy(data.get("value"), section, block),
        gaps=[Gap(g.get("question", ""), g.get("why", "")) for g in data.get("gaps", [])],
        confidence=_fraction(data.get("confidence")),
        based_on=[str(b) for b in data.get("based_on", [])],
        completion=completion,
    )


@dataclass
class BlockRevision:
    """A rewrite of one block, and what became of the passages it had to keep."""

    value: Any
    rationale: str = ""
    kept: list[str] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)
    completion: Completion | None = None

    @property
    def has_content(self) -> bool:
        return bool(self.value.strip()) if isinstance(self.value, str) else bool(self.value)


def revise_system_message(section: Section, block: Block, style: str) -> str:
    """Everything the assistant is told about revising a block, before runtime data."""
    return "\n\n".join(
        part
        for part in [
            prompt_text("revise_block"),
            "## How to write\n\n" + style,
            _section_context(section, block),
            _requirement_targets(section, block),
            prompt_text("never_invent"),
        ]
        if part
    )


async def revise_block(
    view: DocumentView,
    section: Section,
    block: Block,
    style: str,
    *,
    remark: str,
    pins: list[str],
    previous: Any = None,
    history: list[tuple[str, str]] | None = None,
    focus: str = "",
) -> BlockRevision:
    """Rewrite one block to a remark, holding the author's pinned passages.

    The pins are a constraint the prompt asks for and this function *verifies*: a
    pin the answer does not contain is reported, and on the first attempt it is
    handed straight back to the model naming which passage moved. That is the
    contract `propose_pattern` already has — the thing that makes it safe to let a
    model rewrite text somebody had finished with is that the check is a function
    rather than a sentence in a prompt.

    A second failure is reported rather than refused. A proposal is not content
    (DESIGN invariant I), so the useful answer is to show the author the rewrite
    and tell them which passage it moved; refusing outright would throw away a
    draft that may be exactly what they wanted apart from one sentence.
    """
    system = revise_system_message(section, block, style)
    user = _revision_data(
        view,
        section,
        block,
        remark=remark,
        pins=pins,
        previous=previous,
        history=history or [],
        focus=focus,
    )
    schema = revise_response_schema(block)

    written = BlockRevision(value=None)
    for attempt in (1, 2):
        completion = await _complete_json(
            system,
            user,
            schema,
            schema_name=f"revise_{block.key}",
            purpose="revise_block",
            optional=("rationale",),  # the rewrite is the answer; the note is not
        )
        data = completion.data
        value = _tidy(data.get("value"), section, block)
        moved = [p for p in pins if not contains_verbatim(p, _render(value))]
        written = BlockRevision(
            value=value,
            rationale=" ".join(str(data.get("rationale") or "").split()),
            kept=[p for p in pins if p not in moved],
            moved=moved,
            completion=completion,
        )
        if attempt == 2 or not moved or not written.has_content:
            return written
        user += (
            "\n\n## Your previous answer dropped a settled passage\n\n"
            "It no longer contains "
            + ", ".join(f"“{m}”" for m in moved)
            + ". Those are settled: reproduce each one word for word, and rewrite"
            " around them. If what was asked for cannot be done without changing"
            " one, keep it and say so in `rationale`."
        )
    return written


def _revision_data(
    view: DocumentView,
    section: Section,
    block: Block,
    *,
    remark: str,
    pins: list[str],
    previous: Any = None,
    history: list[tuple[str, str]] | None = None,
    focus: str = "",
) -> str:
    """The runtime half: the author's material, the text, and the remark last.

    Deliberately *not* `_runtime_data`. That builder frames the block's content
    with drafting's instruction — "improve on it; do not discard anything it
    establishes" — which is right when filling a block in and wrong here: it
    contradicts every remark that asks for something to be cut, and the model
    obeys the paragraph over the sentence. Observed as a rewrite that returned
    its input unchanged.
    """
    parts = _material(view, section)

    current = _in_spec_order(view.block_value(section.key, block.key), block)
    previous = _in_spec_order(previous, block)
    if current and _render(current).strip():
        parts.append(
            "## What this block says now\n\n"
            "This is the text to work on. The author's remark below says what to do"
            " with it — follow it, including where it asks for something to be"
            " removed, shortened or replaced.\n\n"
            f"{_render(current)}"
        )
    if previous is not None and _render(previous).strip():
        parts.append(
            "## The draft you proposed last time\n\n"
            "The author has not accepted this. Their remark is about this text, and"
            " your answer replaces it.\n\n"
            f"{_render(previous)}"
        )
    parts += _upstream(view, section)

    if pins:
        listed = "\n\n".join(f"{i}. {p}" for i, p in enumerate(pins, start=1))
        parts.append(f"## Settled passages — reproduce each of these word for word\n\n{listed}")
    if history:
        listed = "\n".join(f"- “{asked}” — {outcome}" for asked, outcome in history)
        parts.append(
            "## Earlier in this conversation\n\n"
            "What the author asked before, and what became of your answer. A remark"
            " such as “more of that” refers back to these.\n\n"
            f"{listed}"
        )
    if focus:
        parts.append(
            "## The passage this remark is about\n\n"
            f"> {focus}\n\n"
            "Change this passage to satisfy the remark, and leave the rest of the"
            " block as it is, word for word. Return the whole block."
        )
    parts.append(
        f"## What the author has asked you to change\n\n{remark}\n\n"
        "This is the task. If the text already satisfies it, say so in `rationale`"
        " and return the text unchanged rather than rewriting it for the sake of"
        " answering."
    )
    return "\n\n".join(parts)


#: Messages of a discussion sent back to the model. Older ones are dropped
#: rather than summarised: the block's text carries what was settled.
DISCUSS_HISTORY = 16


def discuss_messages(
    view: DocumentView,
    section: Section,
    block: Block,
    style: str,
    *,
    conversation: list[tuple[str, str]],
    pins: list[str],
    previous: Any = None,
) -> list[dict[str, str]]:
    """The whole chat for one discussion turn: context in the system message,
    then the conversation as alternating turns, the author's newest last."""
    context = _material(view, section)
    current = _in_spec_order(view.block_value(section.key, block.key), block)
    context.append(
        "## What this block says now\n\n"
        + (_render(current) if current and _render(current).strip() else "(empty)")
    )
    if previous is not None and _render(previous).strip():
        pending = _render(_in_spec_order(previous, block))
        context.append("## A rewrite the author has not decided on yet\n\n" + pending)
    if pins:
        context.append("## Passages the author has settled\n\n" + "\n".join(f"- {p}" for p in pins))
    context += _upstream(view, section)

    system = "\n\n".join(
        part
        for part in [
            prompt_text("discuss_block"),
            "## The house style this document is written in\n\n" + style,
            _section_context(section, block).replace(
                "The block you are drafting", "The block under discussion"
            ),
            _requirement_targets(section, block),
            "# The material\n\n" + "\n\n".join(context),
        ]
        if part
    )
    messages = [{"role": "system", "content": system}]
    for role, content in conversation[-DISCUSS_HISTORY:]:
        role = "user" if role == "author" else "assistant"
        if messages[-1]["role"] == role:
            messages[-1]["content"] += "\n\n" + content
        elif role == "assistant" and len(messages) == 1:
            continue  # a chat has to open with the author
        else:
            messages.append({"role": role, "content": content})
    return messages


async def discuss_block(
    messages: list[dict[str, str]],
    on_text=None,
) -> str:
    return await _complete_text(messages, purpose="discuss_block", on_text=on_text)


@dataclass
class Assignment:
    """One passage of the author's material, filed under one section."""

    section_key: str
    quote: str
    why: str


@dataclass
class Mapping:
    assignments: list[Assignment]
    confidence: float = 0.0
    # Quotations the model produced that are not in the supplied material. Counted
    # rather than silently dropped: a mapping that invents half its quotes is a
    # fact about the model the author should hear about.
    discarded: int = 0
    # Passages the model placed nowhere, on purpose: material that belongs to no
    # section of this document.
    unplaced: int = 0
    # The answer reached the schema's ceiling, so passages past it went unfiled.
    full: bool = False
    ceiling: int = 0


async def map_evidence_to_sections(spec: DocTypeSpec, material: str) -> Mapping:
    """Distribute pasted material across the spec's sections (DESIGN §6.1).

    Nothing here writes to the document. The result is a set of pointers into what
    the author supplied, each one verified to be their own words.
    """
    keys = spec.section_keys
    titles = {s.key: s.title for s in spec.sections}
    system = "\n\n".join(
        [
            prompt_text("map_evidence"),
            _sections_overview(spec),
            prompt_text("never_invent"),
        ]
    )
    user = f"## The author's material\n\n{material}"

    schema = mapping_schema(keys, titles, len(material))
    completion = await _complete_json(
        system,
        user,
        schema,
        schema_name="evidence_mapping",
        purpose="map_evidence",
    )
    data = completion.data

    assignments: list[Assignment] = []
    discarded = unplaced = 0
    nowhere = nowhere_key(keys)
    for raw in data.get("assignments", []):
        section_key = str(raw.get("section") or "")
        quote = str(raw.get("quote") or "").strip()
        if section_key == nowhere:
            unplaced += 1
            continue
        if section_key not in keys or not quote:
            discarded += 1
            continue
        if not quoted_from(quote, material):
            discarded += 1
            continue
        assignments.append(Assignment(section_key, quote, str(raw.get("why") or "").strip()))

    ceiling = schema["properties"]["assignments"]["maxItems"]
    return Mapping(
        assignments,
        float(data.get("confidence") or 0.0),
        discarded,
        unplaced,
        full=len(data.get("assignments", [])) >= ceiling,
        ceiling=ceiling,
    )


@dataclass
class Prefilled:
    """A proposed answer, and the author's own words behind it."""

    question_key: str
    value: Any
    quote: str


async def prefill_answers(
    section: Section, material: str, whole: str | None = None
) -> list[Prefilled]:
    """Propose answers to a section's questions from the author's material.

    `material` is what intake filed under this section; `whole` is everything they
    pasted. Both are sent, because the passages that *belong* to a section and the
    words that *answer its questions* are not the same set — "where did this
    complaint come from?" is answered by an email being from a customer, which no
    mapping would file under the report header. Scoping the call to the section's
    own passages made the assistant honestly answer "not stated" to questions the
    paste plainly settles.

    Quotations are still verified, now against everything the author supplied, so
    widening the context does not widen what may be invented.

    Proposals, not answers: they are stored as `proposed` and become real answers
    only when a person saves them (DESIGN §6.2).
    """
    questions = section.questions
    source = whole if whole and whole.strip() else material
    if not questions or not source.strip():
        return []

    asked = "\n".join(
        f"- `{q.key}` ({q.type}){' — required' if q.required else ''}: {q.prompt}"
        + (f"\n  Hint: {q.hint}" if q.hint else "")
        for q in questions
    )
    system = "\n\n".join(
        [
            prompt_text("prefill_answers"),
            f"## The section\n\n**{section.title}**"
            + (f"\n\n{section.description}" if section.description else ""),
            f"## The questions\n\n{asked}",
            prompt_text("never_invent"),
        ]
    )
    parts = []
    if material.strip():
        parts.append(f"## Filed under this section\n\n{material}")
    if source != material:
        parts.append(
            "## Everything the author supplied\n\n"
            "The passages above are the ones filed here, but an answer may be"
            f" anywhere in this.\n\n{source}"
        )
    user = "\n\n".join(parts)

    completion = await _complete_json(
        system,
        user,
        prefill_schema(questions),
        schema_name=f"prefill_{section.key}",
        purpose="prefill_answers",
    )
    answers = completion.data.get("answers") or {}

    out: list[Prefilled] = []
    for question in questions:
        proposed = answers.get(question.key) or {}
        quote = str(proposed.get("quote") or "").strip()
        if not proposed.get("found") or not quote:
            continue
        if not quoted_from(quote, source):
            continue  # an answer to a question the material does not actually answer
        value = proposed.get("value")
        if isinstance(value, str) and not value.strip():
            continue
        if not _fits(question, value):
            continue
        out.append(Prefilled(question.key, value, quote))
    return out
