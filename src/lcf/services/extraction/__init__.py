"""The third move: finding the answers, and showing how they were found.

Three tiers, in increasing cost, and the engine spends the cheap ones first:

| tier          | cost                          | what its score means      |
|---------------|-------------------------------|---------------------------|
| `pattern`     | nothing                       | how many places it is in  |
| `keyword_ask` | one call per hitting chunk    | the model's confidence    |
| `ask`         | one call per ranked chunk     | the model's confidence    |

Those scores are **not comparable**, so candidates are never ranked in one list:
they are grouped by tier, the groups are ordered by certainty, and the heading
carries the comparison a single number would have faked (EVIDENCE-DESK §6.6).

Nothing here answers a question. It offers candidates, a person accepts them, and
no code path turns one into content — which is what keeps
[invariant I](../../../docs/DESIGN.md) untouched by a feature that reads forty files.
"""

from lcf.ingest import retrieval
from lcf.services.evidence import NotFound, Refused
from lcf.services.extraction.plan import (
    MAX_PATTERN_HITS,
    MAX_UNREAD_LISTED,
    Plan,
    QuestionPlan,
    Scoped,
    Step,
    plan,
)
from lcf.services.extraction.review import (
    Decision,
    Group,
    PassedOver,
    QuestionReview,
    as_markdown,
    decide,
    findings,
    get_candidate,
    review,
    runs_of,
    says_no_more,
)
from lcf.services.extraction.runner import Found, extract_job, run

__all__ = [
    "MAX_PATTERN_HITS",
    "MAX_UNREAD_LISTED",
    "Decision",
    "Found",
    "Group",
    "NotFound",
    "PassedOver",
    "Plan",
    "QuestionPlan",
    "QuestionReview",
    "Refused",
    "Scoped",
    "Step",
    "as_markdown",
    "decide",
    "extract_job",
    "findings",
    "get_candidate",
    "plan",
    "retrieval",
    "review",
    "run",
    "runs_of",
    "says_no_more",
]
