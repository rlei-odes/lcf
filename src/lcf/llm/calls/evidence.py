"""Evidence Desk finding calls: chunk question answering and image captioning."""

from dataclasses import dataclass

from lcf.llm.calls._helpers import _complete_json, _complete_json_with_images
from lcf.llm.provider import Completion
from lcf.llm.provider import prompt as prompt_text
from lcf.llm.quoting import quoted_from
from lcf.llm.schemas import captions_schema, chunk_answer_schema


@dataclass
class ChunkAnswer:
    """What one passage had to say about one question."""

    found: bool
    value: str = ""
    quote: str = ""
    confidence: float = 0.0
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
    given before anything is kept. A quote that is not there is discarded and
    counted, which is the same contract intake has — and the count is reported,
    because a model inventing half its quotes is a fact the person should hear.

    Scoped to one chunk rather than to a whole source, which is what makes the
    cost predictable and the provenance exact: the answer belongs to a slice of a
    file with a page number on it.
    """
    body = (chunk_text or "").strip()
    if not prompt.strip() or not body:
        return ChunkAnswer(found=False)

    system = "\n\n".join(
        [
            prompt_text("answer_from_chunk"),
            f"## The question\n\n{prompt}" + _expected(question_type, options),
            prompt_text("never_invent"),
        ]
    )
    user = "## The passage\n\n" + (f"From {where}.\n\n" if where else "") + body

    completion = await _complete_json(
        system,
        user,
        chunk_answer_schema(question_type, options),
        schema_name="chunk_answer",
        purpose="answer_from_chunk",
    )
    data = completion.data
    quote = str(data.get("quote") or "").strip()
    value = str(data.get("value") or "").strip()

    if not data.get("found") or not value or not quote:
        return ChunkAnswer(found=False, completion=completion)
    if not quoted_from(quote, body):
        # The model answered with words that are not in the passage it was
        # shown. Not a candidate: counted, and dropped.
        return ChunkAnswer(found=False, quote=quote, completion=completion)

    return ChunkAnswer(
        found=True,
        value=value,
        quote=quote,
        confidence=float(data.get("confidence") or 0.0),
        completion=completion,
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
        return "\n\nThe answer is a date. Give it as YYYY-MM-DD."
    if kind == "choice" and options:
        return "\n\nThe answer is one of: " + ", ".join(options)
    if kind == "boolean":
        return "\n\nThe answer is either `true` or `false`."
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
