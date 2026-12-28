"""Typed LLM calls.

Each one answers a single question and returns a single schema. Composition —
which calls to make and how to merge them — lives in the engine and services, not
here and not in a prompt.

Split by domain across `flow.py`, `evidence.py`, and `authoring.py` with shared
prompt helpers in `_helpers.py`; every public symbol (and the provider hooks
monkeypatched in tests) is re-exported here.
"""

from lcf.llm.calls._helpers import (
    _fits,
    _fraction,
    _has_material,
    _in_spec_order,
    _language_name,
    _material,
    _render,
    _requirement_targets,
    _runtime_data,
    _section_context,
    _sections_overview,
    _tidy,
    _upstream,
    _without_heading,
    resolve_style,
)
from lcf.llm.calls.authoring import (
    QUESTION_TYPES,
    ProposedCriterion,
    ProposedPattern,
    ProposedQuestion,
    ProposedTerm,
    propose_criterion,
    propose_keywords,
    propose_pattern,
    propose_questions,
)
from lcf.llm.calls.evidence import (
    Caption,
    ChunkAnswer,
    ChunkAnswers,
    answer_from_chunk,
    answers_from_chunk,
    caption_images,
)
from lcf.llm.calls.flow import (
    DISCUSS_HISTORY,
    Assignment,
    BlockDraft,
    BlockRevision,
    Gap,
    Mapping,
    Prefilled,
    discuss_block,
    discuss_messages,
    draft_block,
    draft_system_message,
    map_evidence_to_sections,
    prefill_answers,
    revise_block,
    revise_system_message,
)
from lcf.llm.provider import (
    Completion,
    complete_json,
    complete_json_with_images,
    complete_text,
)

__all__ = [
    "DISCUSS_HISTORY",
    "QUESTION_TYPES",
    "Assignment",
    "BlockDraft",
    "BlockRevision",
    "Caption",
    "ChunkAnswer",
    "ChunkAnswers",
    "Completion",
    "Gap",
    "Mapping",
    "Prefilled",
    "ProposedCriterion",
    "ProposedPattern",
    "ProposedQuestion",
    "ProposedTerm",
    "_fits",
    "_fraction",
    "_has_material",
    "_in_spec_order",
    "_language_name",
    "_material",
    "_render",
    "_requirement_targets",
    "_runtime_data",
    "_section_context",
    "_sections_overview",
    "_tidy",
    "_upstream",
    "_without_heading",
    "answer_from_chunk",
    "answers_from_chunk",
    "caption_images",
    "complete_json",
    "complete_json_with_images",
    "complete_text",
    "discuss_block",
    "discuss_messages",
    "draft_block",
    "draft_system_message",
    "map_evidence_to_sections",
    "prefill_answers",
    "propose_criterion",
    "propose_keywords",
    "propose_pattern",
    "propose_questions",
    "resolve_style",
    "revise_block",
    "revise_system_message",
]
