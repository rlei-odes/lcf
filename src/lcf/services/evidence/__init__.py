"""The evidence desk: gathering material, and saying what has to come out of it.

The contract for the first two of the desk's three moves. Extraction — the third
— is `services/extraction/`, because it is the only part that spends model
calls and keeping it separate keeps the gather and formulate paths testable
without one.

Nothing here writes a document. A case is a pile of somebody's material and a
list of questions about it; the bridge to the flow area is an export a person
reads (EVIDENCE-DESK §11).
"""

from lcf.services.evidence.assets import (
    asset_bytes,
    assets_of,
    caption_job,
    decide_asset,
    describe_asset,
    get_asset,
    label_asset,
)
from lcf.services.evidence.cases import (
    CaseRow,
    NotFound,
    Refused,
    create_case,
    delete_case,
    get_case,
    recent_cases,
    touch,
)
from lcf.services.evidence.questions import (
    KEY_LENGTH,
    add_command,
    add_question,
    delete_set,
    edit_question,
    get_question,
    list_sets,
    load_set,
    move_question,
    questions_of,
    remove_command,
    remove_question,
    save_set,
    set_commands,
    slug,
)
from lcf.services.evidence.sources import (
    Removed,
    add_file,
    add_paste,
    case_chunks,
    chunk_counts,
    chunks_of,
    counts,
    get_source,
    parse_source_job,
    remove_source,
    set_language,
    sources_of,
)

__all__ = [
    "KEY_LENGTH",
    "CaseRow",
    "NotFound",
    "Refused",
    "Removed",
    "add_command",
    "add_file",
    "add_paste",
    "add_question",
    "asset_bytes",
    "assets_of",
    "caption_job",
    "case_chunks",
    "chunk_counts",
    "chunks_of",
    "counts",
    "create_case",
    "decide_asset",
    "delete_case",
    "delete_set",
    "describe_asset",
    "edit_question",
    "get_asset",
    "get_case",
    "get_question",
    "get_source",
    "label_asset",
    "list_sets",
    "load_set",
    "move_question",
    "parse_source_job",
    "questions_of",
    "recent_cases",
    "remove_command",
    "remove_question",
    "remove_source",
    "save_set",
    "set_commands",
    "set_language",
    "slug",
    "sources_of",
    "touch",
]
