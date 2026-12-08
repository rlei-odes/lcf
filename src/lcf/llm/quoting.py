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
