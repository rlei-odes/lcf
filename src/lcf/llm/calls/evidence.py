"""Evidence Desk finding calls: chunk question answering and image captioning."""

from dataclasses import dataclass, field

from lcf.ingest import values
from lcf.llm.calls._helpers import _complete_json, _complete_json_with_images
from lcf.llm.provider import Completion
from lcf.llm.provider import prompt as prompt_text
from lcf.llm.quoting import quoted_in_full
from lcf.llm.schemas import captions_schema, chunk_answer_schema, chunk_answers_schema


@dataclass
class ChunkAnswer:
    """What one passage had to say about one question."""

    found: bool
    value: str = ""
    quote: str = ""
    confidence: float = 0.0
    completion: Completion | None = None
    # Why an answer the model gave was not kept: `quote_rejected` when its quote
    # is not in the passage, `value_rejected` when its value is not in its quote.
    # Empty when the passage simply does not say.
    rejected: str = ""


@dataclass
class ChunkAnswers:
    """Everything one passage had to say about a question with several answers."""

    answers: list[ChunkAnswer] = field(default_factory=list)
    # The list came back as long as it may be, so the passage may hold more.
    full: bool = False
    completion: Completion | None = None


async def answer_from_chunk(
    prompt: str,
    chunk_text: str,
    question_type: str = "text",
    options: list[str] | None = None,
    where: str = "",
) -> ChunkAnswer:
    """Ask one authored question of one chunk (EVIDENCE-DESK §8).

    A *finding* call: its output becomes a candidate, so it carries the
    never-invent frame and its quotation is verified against the chunk it was
    given before anything is kept, and an identifier or a number against its
    quotation. What fails either is discarded and counted — and the count is
    reported, because a model inventing half its quotes is a fact the person
    should hear.

    Scoped to one chunk rather than to a whole source, which is what makes the
    cost predictable and the provenance exact: the answer belongs to a slice of a
    file with a page number on it.
    """
    body = (chunk_text or "").strip()
    if not prompt.strip() or not body:
        return ChunkAnswer(found=False)

    completion = await _complete_json(
        *_messages(prompt, body, question_type, options, where, _ONE),
        chunk_answer_schema(question_type, options),
        schema_name="chunk_answer",
        purpose="answer_from_chunk",
    )
    data = completion.data
    quote = str(data.get("quote") or "").strip()
    value = str(data.get("value") or "").strip()

    if not data.get("found") or not value or not quote:
        return ChunkAnswer(found=False, completion=completion)
    answer = _checked(data, body, question_type)
    answer.completion = completion
    return answer


async def answers_from_chunk(
    prompt: str,
    chunk_text: str,
    question_type: str = "text",
    options: list[str] | None = None,
    where: str = "",
) -> ChunkAnswers:
    """`answer_from_chunk`, for a question with several answers.

    Still one call per passage. Each entry carries its own quote and is checked
    on its own, so one bad entry costs only itself.
    """
    body = (chunk_text or "").strip()
    if not prompt.strip() or not body:
        return ChunkAnswers()

    schema = chunk_answers_schema(question_type, options)
    completion = await _complete_json(
        *_messages(prompt, body, question_type, options, where, _SEVERAL),
        schema,
        schema_name="chunk_answers",
        purpose="answers_from_chunk",
    )
    data = completion.data
    entries = (data.get("answers") or []) if data.get("found") else []
    return ChunkAnswers(
        answers=[
            _checked(entry, body, question_type)
            for entry in entries
            if str(entry.get("value") or "").strip()
        ],
        full=len(entries) >= schema["properties"]["answers"]["maxItems"],
        completion=completion,
    )


_ONE = (
    "\n\nThis question takes one answer. If the passage contains more than one,"
    " give the one the question most directly asks for."
)
_SEVERAL = (
    "\n\nThis question takes several answers. List every one this passage gives,"
    " once each, with its own quotation: the passage is read only this once, so"
    " an answer left out here is lost. If it gives none, `found` is false and the"
    " list is empty."
)


def _messages(
    prompt: str, body: str, question_type: str, options: list[str] | None, where: str, count: str
) -> tuple[str, str]:
    system = "\n\n".join(
        [
            prompt_text("answer_from_chunk"),
            f"## The question\n\n{prompt}" + _expected(question_type, options) + count,
            prompt_text("never_invent"),
        ]
    )
    return system, "## The passage\n\n" + (f"From {where}.\n\n" if where else "") + body


def _checked(entry: dict, body: str, question_type: str) -> ChunkAnswer:
    """One answer, kept only if its quote and its value both hold up."""
    quote = str(entry.get("quote") or "").strip()
    value = str(entry.get("value") or "").strip()
    rejected = ""
    if not quoted_in_full(quote, body):
        rejected = "quote_rejected"
    elif not values.appears_in(value, quote, question_type):
        rejected = "value_rejected"
    return ChunkAnswer(
        found=not rejected,
        value=value,
        quote=quote,
        confidence=float(entry.get("confidence") or 0.0),
        rejected=rejected,
    )


def _expected(question_type: str, options: list[str] | None) -> str:
    """What shape of answer this question takes, said in the prompt too.

    The schema already constrains the JSON, but the shape *inside* a string is
    not something a grammar can hold — which is why `ingest/values.py` validates
    the result afterwards. Saying it here as well costs a line and reduces how
    often that validation has to throw an answer away.
    """
    kind = (question_type or "text").lower()
    if kind == "identifier":
        return "\n\nThe answer is an identifier: a code or reference, not a sentence."
    if kind == "number":
        return "\n\nThe answer is a measured value. Keep its units and its decimal separator."
    if kind == "date":
        return (
            "\n\nThe answer is a date. Give it as YYYY-MM-DD. Where the passage leaves out"
            " the year, or names a day by when it was written (`last Thursday`), work the"
            " date out from the day the passage was sent, which is part of what you were"
            " given. Where no such day is given, or no single day is meant, the passage"
            " does not answer the question. The quotation stays as written."
        )
    if kind == "choice" and options:
        return "\n\nThe answer is one of: " + ", ".join(options)
    if kind == "boolean":
        return (
            "\n\nThe answer is either `true` or `false`. A passage that declines or rules"
            " out what is asked answers it with `false`; only one that says nothing either"
            " way does not answer it."
        )
    return ""


@dataclass
class Caption:
    n: int
    caption: str
    evidence: bool = True


async def caption_images(images: list[tuple[bytes, str]]) -> list[Caption]:
    """Describe a batch of images, within the per-call budget.

    The last of the eight calls ARCHITECTURE §5.2 named and never built, and the
    only one that sends image content. Batched by the caller to
    `LCF_LLM_MAX_IMAGES_PER_CALL`, because that is a property of the model rather
    than of the code.

    The caption is evidence about an image, not a judgement on a part: the prompt
    forbids saying whether something is within tolerance, because one photograph
    with no drawing and no specification cannot support that and a caption
    reading "within tolerance" would be quoted back as if it could.
    """
    if not images:
        return []

    # `never_invent` last, as every finding call composes it. A caption is not
    # prose, but reading the numbers off a photograph is exactly the act the rule
    # governs: a partly obscured batch number completed into a plausible one is
    # the same failure as an invented measurement, and harder to catch, because
    # nobody re-reads a thumbnail.
    system = "\n\n".join([prompt_text("caption_images"), prompt_text("never_invent")])
    user = (
        f"## The images\n\nThere are {len(images)}, in order. Answer with one entry"
        " for each, numbered from 1."
    )
    completion = await _complete_json_with_images(
        system,
        user,
        images,
        captions_schema(len(images)),
        schema_name="captions",
        purpose="caption_images",
    )

    out: list[Caption] = []
    for entry in completion.data.get("captions") or []:
        try:
            n = int(entry.get("n"))
        except (TypeError, ValueError):
            continue
        if not 1 <= n <= len(images):
            continue
        caption = " ".join(str(entry.get("caption") or "").split())
        if caption:
            out.append(Caption(n=n, caption=caption, evidence=bool(entry.get("evidence", True))))
    return out
