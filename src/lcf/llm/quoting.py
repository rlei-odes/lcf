"""Holding model output to the words it was given.

The same mechanism serves two jobs that look unrelated. A judged check may only
call a point established if it can quote the text that establishes it; intake may
only file a fragment under a section if the fragment is really in what the author
pasted. Both are the same question — *are these the author's words, or the
model's?* — and both answers have to be verifiable without a person re-reading
the source.

So it lives in one place, and anything that asks a model for a quotation checks
it here before acting on it.
"""

import re

_ELLIPSIS = re.compile(r"\s*(?:\.{3}|…)\s*")
_MARKED_ELLIPSIS = re.compile(r"\s*[\[(]?(?:\.{3,}|…)[\])]?\s*")

# Punctuation that joins the characters either side of it into one token.
_STARTS_WHOLE = r"(?<!\w)(?<!\w[-/_])(?<!\d[.,'’])"
_ENDS_WHOLE = r"(?!\w)(?![-/_]\w)(?![.,'’]\d)"


def contains_verbatim(passage: str, source: str) -> bool:
    """Is the entire passage present in `source`, forgiving only whitespace and casing?

    Used for author-pinned passages in a rewrite: keeping the opening words while
    rewriting the end is a moved pin, not a match.
    """
    needle = " ".join(passage.split()).casefold()
    if not needle:
        return False
    haystack = " ".join(source.split()).casefold()
    return needle in haystack


def quoted_from(quote: str, source: str) -> bool:
    """Is this quote actually in the source?

    Compared on collapsed whitespace and casing, because a model reflows text it
    quotes. Ellipses (`...` / `…`) are honoured by checking that every segment
    appears in order. For long un-elided quotes, both the opening and closing
    words must appear in order — forgiving a minor mid-quote slip without letting
    a fabricated tail hide behind a real opening.
    """
    haystack = " ".join(source.split()).casefold()
    needle = " ".join(quote.split()).casefold()
    if not needle:
        return False
    if needle in haystack:
        return True

    if "..." in needle or "…" in needle:
        parts = [p.strip() for p in _ELLIPSIS.split(needle) if p.strip()]
        if not parts:
            return False
        pos = 0
        for part in parts:
            at = haystack.find(part, pos)
            if at == -1:
                return False
            pos = at + len(part)
        return True

    words = needle.split()
    if len(words) > 8:
        anchor = min(6, len(words) // 2)
        head = " ".join(words[:anchor])
        tail = " ".join(words[-anchor:])
        start = haystack.find(head)
        return start != -1 and haystack.find(tail, start + len(head)) != -1
    return False


def quoted_in_full(quote: str, source: str) -> bool:
    """Is every word of this quote in the source, and none of them cut short?

    What extraction holds an answer to. Forgives whitespace, casing and marked
    ellipses, whose segments must appear in order. A segment must also begin and
    end on whole tokens: `batch LOT-2026-04` is not a quotation of
    `batch LOT-2026-0417`.
    """
    haystack = " ".join(source.split()).casefold()
    needle = " ".join(quote.split()).casefold()
    if not needle:
        return False
    if _find_whole(needle, haystack, 0) is not None:
        return True

    parts = [p for p in _MARKED_ELLIPSIS.split(needle) if p]
    if not parts or parts == [needle]:
        return False
    pos = 0
    for part in parts:
        end = _find_whole(part, haystack, pos)
        if end is None:
            return False
        pos = end
    return True


def _find_whole(needle: str, haystack: str, start: int) -> int | None:
    """Where the first whole-token occurrence ends, or None."""
    before = _STARTS_WHOLE if needle[0].isalnum() else ""
    after = _ENDS_WHOLE if needle[-1].isalnum() else ""
    hit = re.compile(before + re.escape(needle) + after).search(haystack, start)
    return hit.end() if hit else None
