"""Shared prompt-assembly, value-tidying, and provider-dispatch helpers for LLM calls."""

import json
import re
import sys
from typing import Any

from lcf.engine.view import DocumentView
from lcf.llm.provider import prompt as prompt_text
from lcf.spec.describe import UNTOLD_KINDS, describe_requirement
from lcf.spec.models import Block, DocTypeSpec, Section


def _pkg():
    """Look up the `lcf.llm.calls` package so tests monkeypatching `calls.complete_*` work."""
    return sys.modules["lcf.llm.calls"]


async def _complete_json(*args: Any, **kwargs: Any):
    return await _pkg().complete_json(*args, **kwargs)


async def _complete_text(*args: Any, **kwargs: Any):
    return await _pkg().complete_text(*args, **kwargs)


async def _complete_json_with_images(*args: Any, **kwargs: Any):
    return await _pkg().complete_json_with_images(*args, **kwargs)


_LANGUAGE_NAMES = {
    "de": "German",
    "en": "English",
    "fr": "French",
    "it": "Italian",
    "es": "Spanish",
    "nl": "Dutch",
}


def _language_name(code: str) -> str:
    return _LANGUAGE_NAMES.get((code or "").lower(), "English and possibly other languages")


def _fits(question: Any, value: Any) -> bool:
    """Is this proposal something the question's own field could hold?

    Constrained decoding fixes the JSON type but not the shape inside a string: a
    date question comes back as "8 September" often enough. That value would reach
    a date input, which silently shows nothing — the author sees an empty field
    below a note saying where the answer came from, which is worse than not
    proposing. So it is discarded, and they are simply asked.
    """
    if str(question.type) == "date":
        return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value).strip()))
    if str(question.type) == "choice":
        return str(value) in (question.options or [])
    return True


def _sections_overview(spec: DocTypeSpec) -> str:
    """What each section is for, so a passage can be placed by meaning."""
    lines = []
    for section in spec.sections:
        parts = [f"### `{section.key}` — {section.title}"]
        if section.description:
            parts.append(section.description)
        # What it is made of, as well as what it asks: a section with no
        # questions would otherwise be placed by its title and description alone.
        made_of = [b.label for b in section.blocks if b.label]
        if made_of:
            parts.append("It holds: " + "; ".join(made_of) + ".")
        asked = [q.prompt for q in section.questions]
        if asked:
            parts.append("It has to answer: " + " ".join(asked))
        lines.append("\n".join(parts))
    return "## The sections of this document\n\n" + "\n\n".join(lines)


def _section_context(section: Section, block: Block) -> str:
    lines = [f"## The section\n\n**{section.title}**"]
    if section.description:
        lines.append(section.description)
    if section.guidance:
        lines.append(f"Guidance for this section: {section.guidance}")
    lines.append(f"\n## The block you are drafting\n\n**{block.label}** ({block.kind})")
    if block.hint:
        lines.append(f"Hint: {block.hint}")
    if block.kind == "table":
        columns = ", ".join(f"{c.label} (`{c.key}`)" for c in block.columns)
        lines.append(f"Columns: {columns}")
    if block.kind == "keyvalue":
        fields = ", ".join(f"{f.label} (`{f.key}`)" for f in block.fields)
        lines.append(f"Fields: {fields}")
    return "\n\n".join(lines)


def _requirement_targets(section: Section, block: Block) -> str:
    """Render this block's own checks as drafting targets.

    The same rule is the instruction and the grade, so the two cannot drift apart
    and neither has to be written twice (DESIGN §5.8).

    Except `present`: "must not be empty" tells a model nothing about what to
    write, and pushes it to fill a block the evidence leaves empty — where the
    honest draft is a gap.
    """
    targets = [
        describe_requirement(r)
        for r in section.requirements
        if r.block == block.key and r.kind not in UNTOLD_KINDS
    ]
    targets = [t for t in targets if t]
    if not targets:
        return ""
    body = "\n".join(f"- {t}" for t in targets)
    return (
        "## What this block will be checked against\n\n"
        "Your draft is graded on these. Satisfy what the evidence supports, and "
        f"raise a gap for anything it does not.\n\n{body}"
    )


def _fraction(value: Any) -> float:
    """A confidence the UI can multiply by 100.

    `{"type": "number"}` described as "0 to 1" does not stop a model answering
    `5`, and the panel printed "confidence 500%". A grammar cannot express a
    range, so the clamp belongs here rather than in the schema or the template.
    """
    try:
        return min(1.0, max(0.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _has_material(view: DocumentView, section: Section) -> bool:
    """Has the author supplied anything about this section to draft from?"""
    answers = view.answers.get(section.key) or {}
    return any(v not in (None, "", []) for v in answers.values()) or bool(
        view.evidence.get(section.key)
    )


def _material(view: DocumentView, section: Section) -> list[str]:
    """What the author has supplied about a section — the same for every call.

    Split out from `_runtime_data` because the *content* of a block has to be
    framed differently depending on what is being asked about it, and everything
    around it does not.
    """
    parts: list[str] = []

    answers = view.answers.get(section.key, {})
    if answers:
        lines = []
        for question in section.questions:
            value = answers.get(question.key)
            if value not in (None, ""):
                lines.append(f"**{question.prompt}**\n{value}")
        if lines:
            parts.append("## What the author told you\n\n" + "\n\n".join(lines))

    supplied = view.evidence.get(section.key) or []
    if supplied:
        passages = "\n\n".join(f"> {quote}" for quote in supplied)
        parts.append(
            "## What the author supplied about this section\n\n"
            "Their own words, from the material they pasted. Draft from these; do"
            " not go beyond them.\n\n"
            f"{passages}"
        )
    return parts


def _upstream(view: DocumentView, section: Section) -> list[str]:
    """Sections this one was built on, so what is written stays consistent."""
    upstream = []
    for key in section.depends_on:
        content = view.content.get(key)
        if not content:
            continue
        upstream.append(f"### {key}\n\n{_render(content)}")
    return ["## Sections this one follows from\n\n" + "\n\n".join(upstream)] if upstream else []


def _runtime_data(view: DocumentView, section: Section, block: Block) -> str:
    parts = _material(view, section)

    current = _in_spec_order(view.block_value(section.key, block.key), block)
    if current:
        parts.append(
            "## What this block currently contains\n\n"
            "Improve on it; do not discard anything it establishes.\n\n"
            f"{_render(current)}"
        )

    parts += _upstream(view, section)

    if not parts:
        return (
            "The author has supplied nothing for this section yet. Return an empty "
            "value and ask for what you would need."
        )
    return "\n\n".join(parts)


_MARKER = re.compile(r"^[\s\-*•·>–—.:;]+")


def _tidy(value: Any, section: Section, block: Block) -> Any:
    """A block's value without what a model adds around the content.

    Prose loses a first line that only repeats a title. A list loses the bullet,
    quote mark or stray punctuation a model sometimes puts in front of each item:
    the list is already a list, and the marker would be printed as text.
    """
    if block.kind == "list" and isinstance(value, list):
        items = [_MARKER.sub("", str(v)).strip() if isinstance(v, str) else v for v in value]
        return [v for v in items if v not in ("", None)]
    return _without_heading(value, section, block)


def _without_heading(value: Any, section: Section, block: Block) -> Any:
    """Prose without a first line that only repeats the section or block title.

    The prompt names both in bold, and a model writing the block sometimes opens
    with one of them. The export already prints the heading, so it would appear
    twice.
    """
    if not isinstance(value, str):
        return value
    first, _, rest = value.lstrip().partition("\n")
    titles = {" ".join(t.split()).casefold() for t in (section.title, block.label) if t}
    if " ".join(first.strip("#*_: \t").split()).casefold() in titles:
        return rest.lstrip()
    return value


def _in_spec_order(value: Any, block: Block) -> Any:
    """Fields and columns in the order the block declares them.

    Stored values keep whatever order they were written in. The answer schema
    asks for the declared order, and a model shown one order and asked for the
    other reports having "fixed" it.
    """
    if isinstance(value, dict) and block.fields:
        order = [f.key for f in block.fields]
        return {k: value[k] for k in order if k in value} | {
            k: v for k, v in value.items() if k not in order
        }
    if isinstance(value, list) and block.columns:
        return [_in_spec_order_row(row, block) for row in value]
    return value


def _in_spec_order_row(row: Any, block: Block) -> Any:
    if not isinstance(row, dict):
        return row
    order = [c.key for c in block.columns]
    return {k: row[k] for k in order if k in row} | {k: v for k, v in row.items() if k not in order}


def _render(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, indent=2, ensure_ascii=False)


def resolve_style(spec: DocTypeSpec, section: Section) -> str:
    """System default → document type → section (DESIGN §5.6)."""
    layers = [prompt_text("style_default")]
    if spec.style:
        layers.append(spec.style.strip())
    if section.style:
        layers.append(section.style.strip())
    return "\n\n".join(layers)
