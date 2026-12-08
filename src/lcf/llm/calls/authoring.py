"""Authoring & spec-builder suggestion calls: patterns, keywords, criteria, questions."""

from dataclasses import dataclass

from lcf.llm.calls._helpers import _complete_json, _language_name
from lcf.llm.provider import Completion
from lcf.llm.provider import prompt as prompt_text
from lcf.llm.schemas import (
    CRITERION_SCHEMA,
    KEYWORDS_SCHEMA,
    PATTERN_SCHEMA,
    QUESTIONS_SCHEMA,
)


@dataclass
class ProposedPattern:
    pattern: str
    note: str = ""
    completion: Completion | None = None


async def propose_pattern(prompt: str, examples: list[str]) -> ProposedPattern:
    """Write a regular expression that matches these example values.

    An *authoring* call. Its output is a **parameter**, not a candidate — inert
    until a run uses it, and verified by execution in between: it must `fullmatch`
    every example, must not match the empty string, and must finish inside a
    timeout on real material (`ingest/retrieval.py`). That verification is why
    this is the one place in the product where asking a model for code is the
    right move, and it is also why this call does not compose `never_invent`:
    there is no evidence to stay faithful to, and the rule it must obey is
    enforced by a function rather than by wording.
    """
    wanted = [e.strip() for e in examples if e and e.strip()]
    if not wanted:
        raise ValueError("there are no examples to build a pattern from")

    system = prompt_text("propose_pattern")
    listed = "\n".join(f"- `{e}`" for e in wanted)
    user = (
        f"## What is being looked for\n\n{prompt or 'a value of this kind'}\n\n"
        f"## Real examples, every one of which your pattern must match\n\n{listed}"
    )

    # One retry, told exactly which examples it missed. The verification that
    # makes this call safe is a function, so its result is something the model
    # can be handed back - and a person who pasted two differently shaped
    # examples should not have to press the button again to get the alternation
    # the model is perfectly capable of writing.
    written = ProposedPattern(pattern="")
    for attempt in (1, 2):
        completion = await _complete_json(
            system, user, PATTERN_SCHEMA, schema_name="pattern", purpose="propose_pattern"
        )
        written = ProposedPattern(
            pattern=str(completion.data.get("pattern") or "").strip(),
            note=" ".join(str(completion.data.get("note") or "").split()),
            completion=completion,
        )
        if attempt == 2 or not written.pattern:
            return written
        missed = _unmatched(written.pattern, wanted)
        if not missed:
            return written
        user += (
            f"\n\n## Your previous answer\n\n`{written.pattern}` does not match "
            + ", ".join(f"`{m}`" for m in missed)
            + ". Write one that matches every example above. Where the examples have "
            "genuinely different shapes, alternation is the right answer: "
            "`(?:SHAPE-A|SHAPE-B)`."
        )
    return written


def _unmatched(pattern: str, examples: list[str]) -> list[str]:
    """Which examples this pattern fails, or none. Never raises."""
    from lcf.ingest import retrieval

    try:
        return retrieval.fullmatch_all(pattern, examples)
    except Exception:  # noqa: BLE001 - an unusable pattern is the caller's to report
        return list(examples)


@dataclass
class ProposedTerm:
    term: str
    why: str = ""


async def propose_keywords(
    prompt: str, language: str = "en", already: list[str] | None = None
) -> list[ProposedTerm]:
    """Suggest the words a passage answering this question is likely to contain.

    The other *authoring* call, and verified differently: by a person ticking the
    terms to keep. Doing it here rather than expanding the query at run time is
    what keeps a run deterministic and keeps the cost estimate honest — a term
    nobody saw could quietly turn a narrowed question into an unnarrowed one, and
    three calls into forty (EVIDENCE-DESK §5.4).
    """
    if not prompt.strip():
        return []

    known = [t for t in (already or []) if t.strip()]
    system = prompt_text("propose_keywords")
    user = "\n\n".join(
        part
        for part in [
            f"## The question\n\n{prompt}",
            f"## The material is in\n\n{_language_name(language)}",
            ("## Already on the list — do not repeat these\n\n" + ", ".join(known))
            if known
            else "",
            # Without the shape spelled out, the schema-constrained model closed
            # the list at once — `{"terms": []}` every time — while the same
            # prompt unconstrained gave six good terms.
            'Answer as {"terms": [{"term": "…", "why": "…"}, …]}.',
        ]
        if part
    )

    completion = await _complete_json(
        system, user, KEYWORDS_SCHEMA, schema_name="keywords", purpose="propose_keywords"
    )
    out: list[ProposedTerm] = []
    seen = {t.casefold() for t in known}
    for entry in completion.data.get("terms") or []:
        term = " ".join(str(entry.get("term") or "").split())
        if not term or term.casefold() in seen:
            continue
        seen.add(term.casefold())
        out.append(ProposedTerm(term=term, why=" ".join(str(entry.get("why") or "").split())))
    return out


@dataclass
class ProposedCriterion:
    title: str
    kind: str
    must_mention: list[str]
    rubric: str


async def propose_criterion(
    spec: dict, section_key: str, question_key: str | None = None
) -> ProposedCriterion | None:
    """Suggest a quality criterion for one section, from the questions it asks.

    With `question_key`, the criterion is for that one question — does the
    finished section answer it — and the section's other questions are context.

    An authoring call, like `propose_keywords`: what comes back is added to a
    draft the person reads and edits before anything is published. `spec` is the
    draft's raw JSON, which need not validate yet. None means the answer was
    empty and there is nothing to offer.
    """
    from lcf.services.drafts import sentence

    sec = next((x for x in spec.get("sections") or [] if x.get("key") == section_key), None)
    if sec is None:
        return None

    def lines(items: list[str]) -> str:
        return "\n".join(f"- {i}" for i in items if i) or "(none)"

    def asked(q: dict) -> str:
        line = q.get("prompt") or q.get("key", "")
        if q.get("hint"):
            line += f" ({q['hint']})"
        if q.get("options"):
            line += " Options: " + ", ".join(str(o) for o in q["options"])
        return line

    every = sec.get("questions") or []
    target = next((q for q in every if q.get("key") == question_key), None)
    if question_key and target is None:
        return None
    questions = [asked(q) for q in every if q is not target]
    blocks = [
        b.get("label", "") + (f": {b['hint']}" if b.get("hint") else "")
        for b in sec.get("blocks") or []
    ]
    checks = [sentence(r) for r in sec.get("requirements") or []]
    checks += [
        c.get("title", "")
        for c in spec.get("quality_criteria") or []
        if c.get("scope") != "document" and section_key in (c.get("scope") or [])
    ]

    user = "\n\n".join(
        [
            f"## The document type\n\n{spec.get('title', '')}: {spec.get('description', '')}",
            f"## Written in\n\n{_language_name(spec.get('language', 'en'))}",
            f"## The section\n\n{sec.get('title', '')}\n\n{sec.get('description', '')}".strip(),
            f"## Guidance for writing it\n\n{sec.get('guidance') or '(none)'}",
            *(
                [
                    f"## The question this criterion is for\n\n{asked(target)}",
                    f"## The section's other questions, for context\n\n{lines(questions)}",
                ]
                if target
                else [f"## Questions the author answers first\n\n{lines(questions)}"]
            ),
            f"## What gets written in it\n\n{lines(blocks)}",
            f"## Checks it already has\n\n{lines(checks)}",
        ]
    )
    completion = await _complete_json(
        prompt_text("propose_criterion"),
        user,
        CRITERION_SCHEMA,
        schema_name="criterion",
        purpose="propose_criterion",
    )
    data = completion.data
    kind = "mentions" if data.get("kind") == "mentions" else "rubric"
    points = [" ".join(str(p).split()) for p in data.get("must_mention") or []]
    points = [p for p in points if p]
    rubric = " ".join(str(data.get("rubric") or "").split())
    if (kind == "mentions" and not points) or (kind == "rubric" and not rubric):
        return None
    title = " ".join(str(data.get("title") or "").split())[:80]
    # A section's name is not a criterion's: with several in one section they
    # would all read alike. The question it came from at least says what it checks.
    if not title or title.casefold() == str(sec.get("title", "")).casefold():
        title = ((target or {}).get("prompt") or sec.get("title", ""))[:80]
    return ProposedCriterion(
        title=title,
        kind=kind,
        must_mention=points if kind == "mentions" else [],
        rubric=rubric if kind == "rubric" else "",
    )


@dataclass
class ProposedQuestion:
    prompt: str
    type: str
    options: list[str]
    hint: str
    why: str


QUESTION_TYPES = ("text", "choice", "date", "number")


async def propose_questions(spec: dict, section_key: str) -> list[ProposedQuestion]:
    """Suggest the questions a section's content is written from.

    An authoring call, like `propose_criterion`: read from the section's purpose
    and its blocks, offered to the rule builder, and added only when kept. The
    schema asks for at least one; what comes back empty is what duplicated a
    question the section already asks.
    """
    sec = next((x for x in spec.get("sections") or [] if x.get("key") == section_key), None)
    if sec is None:
        return []

    def block_line(b: dict) -> str:
        line = f"{b.get('label', '')} ({b.get('kind', 'prose')})"
        parts = b.get("columns") or b.get("fields") or []
        if parts:
            line += ": " + ", ".join(str(c.get("label", "")) for c in parts)
        if b.get("hint"):
            line += f". {b['hint']}"
        return line

    def lines(items: list[str]) -> str:
        return "\n".join(f"- {i}" for i in items if i) or "(none)"

    asked = [q.get("prompt") or q.get("key", "") for q in sec.get("questions") or []]
    user = "\n\n".join(
        [
            f"## The document type\n\n{spec.get('title', '')}: {spec.get('description', '')}",
            f"## Written in\n\n{_language_name(spec.get('language', 'en'))}",
            f"## The section\n\n{sec.get('title', '')}\n\n{sec.get('description', '')}".strip(),
            f"## Guidance for writing it\n\n{sec.get('guidance') or '(none)'}",
            f"## What it is made of\n\n{lines([block_line(b) for b in sec.get('blocks') or []])}",
            f"## Questions it already asks\n\n{lines(asked)}",
        ]
    )
    completion = await _complete_json(
        prompt_text("propose_questions"),
        user,
        QUESTIONS_SCHEMA,
        schema_name="questions",
        purpose="propose_questions",
    )
    taken = {" ".join(a.split()).casefold() for a in asked}
    out: list[ProposedQuestion] = []
    for entry in completion.data.get("questions") or []:
        text = " ".join(str(entry.get("prompt") or "").split())
        if not text or text.casefold() in taken:
            continue
        taken.add(text.casefold())
        kind = entry.get("type") if entry.get("type") in QUESTION_TYPES else "text"
        options = [" ".join(str(o).split()) for o in entry.get("options") or []]
        options = [o for o in options if o]
        if kind == "choice" and len(options) < 2:
            kind, options = "text", []
        out.append(
            ProposedQuestion(
                prompt=text,
                type=kind,
                options=options if kind == "choice" else [],
                hint=" ".join(str(entry.get("hint") or "").split()),
                why=" ".join(str(entry.get("why") or "").split()),
            )
        )
    return out
