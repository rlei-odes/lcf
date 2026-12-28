"""What a candidate's value is, and whether the question can hold it.

Three jobs, one place, because they all need the same answer and disagreeing
about it would be a bug nobody could see: deduplication needs a normal form,
validation needs to know whether a value fits its question's type, and the card
needs something to display.

The normal form is deliberately **type-dependent and conservative**. `12,05` and
`12.05` are one number, `12 mm` and `12 pcs` are two; `12.03.2026` and `2026-03-12` are one date;
`NW-CL-88213` and `NWCL88213` are two different identifiers, because punctuation
in an identifier is information and merging them would hide a difference that
might be the point (EVIDENCE-DESK §6.5).
"""

import re
import unicodedata
from datetime import date, datetime

from lcf.ingest.text import clean_line

# What a question may expect. The spec model's QuestionType, plus `identifier` —
# the single most common thing being hunted in a document flood, and the one
# whose matching, deduplication and display all differ from free text.
TYPES = frozenset({"text", "identifier", "number", "date", "boolean", "choice"})

# The same vocabulary as a person reads it. Kept beside the set it names so the
# two cannot drift, and so a question header says "Identifier" rather than
# printing a column value at somebody.
TYPE_NAMES = {
    "text": "Text",
    "identifier": "Identifier",
    "number": "Number",
    "date": "Date",
    "boolean": "Yes or no",
    "choice": "One of a list",
}

_SPACE = re.compile(r"\s+")
_EDGE_PUNCTUATION = ".,;:!?\"'()[]{}«»„“”‚‘’<>"
# A leading `<` or a trailing inch mark is part of a measured value.
_NUMBER_EDGES = " .,;:!?()[]{}«»„“”"
_NUMBER_TOKEN = re.compile(r"\d+(?:[.,'’]\d+)*|(?<![\w.,'’])[.,]\d+")
_DASHES = str.maketrans("−–", "--")
# From two: `eine` and `one` are more often an article or a pronoun than a count.
_NUMBER_WORDS = {
    word: str(number)
    for words in (
        "zwei drei vier fünf sechs sieben acht neun zehn elf zwölf",
        "two three four five six seven eight nine ten eleven twelve",
    )
    for number, word in enumerate(words.split(), start=2)
}
_NUMBER_WORD = re.compile(rf"\b(?:{'|'.join(_NUMBER_WORDS)})\b", re.IGNORECASE)
_CURRENCY = r"(?:CHF|EUR|USD|GBP|SFr\.?|Fr\.|€|\$|£)"
# What a number in a quote may be a count or a measure of. An amount of money is
# not read out of `12 pcs`.
_MEASURE = (
    r"(?:[mckµ]?m[23²³]?|[kmµ]?g|t|[mcd]?l|h|s|min|[mkM]?[WVAN]|°C?|K|%|‰|bar|Pa|Hz"
    r"|Stk\.?|Stück|Std\.?|Stunden?|Tage?n?|Arbeitstage?n?|Teile?n?|pcs|parts?|pieces?"
    r"|hours?|days?)"
)
# Words that change what a number says, and so may not be added to one.
_BOUNDS = re.compile(
    r"\b(?:min|max|mind|minimal|maximal|mindestens|höchstens|unter|über|bis|weniger|mehr"
    r"|kleiner|grösser|größer|nicht|kein\w*|under|over|below|above|less|more|least|most"
    r"|up|to|not|no)\b",
    re.IGNORECASE,
)
_TRUE = {"true", "yes", "ja", "y", "1", "wahr"}
_FALSE = {"false", "no", "nein", "n", "0", "falsch"}

# Date forms worth parsing. Numeric only and unambiguous within each form: a
# month name would need a table per language, and a *wrong* date on a passage is
# worse than declining to read one.
_DATE_FORMS = ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d", "%d-%m-%Y", "%d.%m.%y")


def normalise(value: object, question_type: str = "text") -> str:
    """The dedupe key for a value under a question of this type.

    Returns an empty string for a value this type cannot hold, which is what
    `fits` reports on and what the extractor drops.
    """
    raw = _flatten(value)
    if not raw:
        return ""

    kind = (question_type or "text").lower()

    if kind == "number":
        return _number_key(raw)

    if kind == "date":
        parsed = as_date(raw)
        return "" if parsed is None else parsed.isoformat()

    if kind == "boolean":
        parsed = as_boolean(raw)
        return "" if parsed is None else ("true" if parsed else "false")

    if kind == "identifier":
        # Casefolded and whitespace-collapsed, and *internally* nothing more:
        # everything a looser rule would merge inside an identifier is something
        # an engineer might need to tell apart, which is why `NW-CL-88213` and
        # `NWCL88213` stay two values.
        #
        # The edges are a different matter. A document writes „LOT-2026-0417“ or
        # «LOT-2026-0417», and the quotation marks belong to the sentence rather
        # than to the number — no part number begins with a quote. Keeping them
        # would offer the same batch twice, once bare and once as the one mail
        # that quoted it happened to punctuate it.
        return _SPACE.sub("", raw).strip(_EDGE_PUNCTUATION).casefold()

    # text, choice, and anything unrecognised: collapse whitespace, fold case,
    # strip punctuation that only ever sits at an edge, and fold accents so a
    # source that lost its umlauts still deduplicates against one that kept them.
    folded = _SPACE.sub(" ", raw).strip(_EDGE_PUNCTUATION).strip()
    return deaccent(folded).casefold()


def fits(value: object, question_type: str = "text", options: list[str] | None = None) -> bool:
    """Is this something the question's own field could hold?

    The same guard `llm/calls.py:_fits` applies to a prefilled answer, for the
    same reason: constrained decoding fixes the JSON type but not the shape
    inside a string, and a date question comes back as "8 September" often
    enough to matter. A candidate that cannot be held is discarded and counted
    rather than shown, because a card whose value no field will accept is worse
    than no card.
    """
    kind = (question_type or "text").lower()
    if not normalise(value, kind):
        return False
    if kind == "choice":
        allowed = {normalise(option, "text") for option in options or []}
        return not allowed or normalise(value, "text") in allowed
    return True


def appears_in(value: object, quote: str, question_type: str = "text") -> bool:
    """Is this value, whole, among the words quoted for it?

    Asked of `identifier` and `number` only. The other types legitimately reword
    what they quote: a date becomes ISO, a boolean is read out of a sentence.

    Whole, so `12` is not in `112`, `12,05`, `-12` or `10-12`. A number may be
    written with another decimal or thousands separator than the quote uses, or
    as a digit where the quote has a word (`2` for `zwei`), and either kind may be
    spaced differently.

    Three things are allowed for. The currency of an amount, which a table keeps
    in its heading; the name in front of a list, as in `Rütimattstrasse 11, 13
    und 15`; and words describing a number, as in `Technik: CHF 125 pro Stunde`,
    where only the number and its unit are held to the quote.
    """
    kind = (question_type or "text").lower()
    if kind not in ("identifier", "number"):
        return True
    needle, haystack = _flatten(value), _flatten(quote)

    if kind == "number":
        needle = plain_numbers(_words_as_digits(needle)).strip(_NUMBER_EDGES)
        haystack = plain_numbers(_words_as_digits(haystack))
        return bool(needle) and (_quantity_in(needle, haystack) or _described_in(needle, haystack))

    needle, haystack = needle.strip(_EDGE_PUNCTUATION).casefold(), haystack.casefold()
    if not needle:
        return False
    before, after = r"(?<!\w)(?<!\w[-/_.])", r"(?!\w)(?![-/_.]\w)"
    if re.search(before + _spaced(needle) + after, haystack):
        return True
    return _listed_in(needle, haystack, before, after)


# Where a number may begin in a quote: not inside a word, a range or a sign.
_NUMBER_STARTS = r"(?<![\w-])(?<!\w[/_'’])(?<!\d[.,])"


def _quantity_in(needle: str, haystack: str) -> bool:
    """The number with its unit, whole, or an amount short of its currency."""
    # `12` is whole in `12mm`, where the unit was left off.
    after = r"(?![\d_])(?![-/.,'’]\d)" if needle[-1].isdigit() else r"(?!\w)(?!/\w)"
    if re.search(_NUMBER_STARTS + _spaced(needle) + after, haystack):
        return True
    return _amount_in(needle, haystack)


def _amount_in(needle: str, haystack: str) -> bool:
    """An amount whose currency the quote does not put next to it."""
    amount = re.sub(rf"^{_CURRENCY}\s*|\s*{_CURRENCY}$", "", needle)
    if amount == needle or not re.fullmatch(r"-?[\d.,'’]+", amount):
        return False
    other = rf"(?!\s*(?:{_CURRENCY}|{_MEASURE}(?!\w)))"
    after = rf"(?![\d_])(?![-/.,'’]\d){other}"
    return any(
        not re.search(rf"{_CURRENCY}\s*$", haystack[: hit.start()])
        for hit in re.finditer(_NUMBER_STARTS + re.escape(amount) + after, haystack)
    )


def _described_in(needle: str, haystack: str) -> bool:
    """Every quantity of a value that says more about it than the quote does.

    `Technik: CHF 125 pro Stunde` out of `Technik CHF 125`. The words are not
    checked, except those that would turn the number into another claim.
    """
    quoted = haystack.casefold()
    if any(w.group(0).casefold() not in quoted.split() for w in _BOUNDS.finditer(needle)):
        return False
    for stated, opposite in (
        ("inkl", "exkl"),
        ("exkl", "inkl"),
        ("incl", "excl"),
        ("excl", "incl"),
    ):
        if stated in needle.casefold() and stated not in quoted and opposite in quoted:
            return False

    numbers = list(re.finditer(r"(?<![\w.,'’])\d+(?:[.,'’]\d+)*", needle))
    if not numbers:
        return False
    for number in numbers:
        ahead, behind = needle[: number.start()], needle[number.end() :]
        # A range, a compound or a sign is part of the number, not a description.
        if re.search(r"[-+<>≤≥±~/x×]\s*$", ahead) or re.match(r"\s*[-/x×]\s*\d", behind):
            return False
        prefix = re.search(rf"({_CURRENCY})\s*$", ahead)
        suffix = re.match(rf"\s*({_CURRENCY})(?!\w)", behind)
        if currency := prefix or suffix:
            forms = [f"{currency[1]} {number[0]}", f"{number[0]} {currency[1]}"]
        else:
            unit = re.match(r"\s*([^\W\d_][\w²³/]*|°C?|[%‰])", behind)
            forms = [f"{number[0]} {unit[1]}" if unit else number[0]]
        if not any(_quantity_in(form, haystack) for form in forms):
            return False
    return True


def _listed_in(needle: str, haystack: str, before: str, after: str) -> bool:
    """`Rütimattstrasse 13` out of `Rütimattstrasse 11, 13 und 15`."""
    name, _, last = needle.rpartition(" ")
    if not name or not re.search(r"\d", last):
        return False
    earlier = r"(?:[^\s,;&]*\d[^\s,;&]*\s*(?:[,;&]|\b(?:und|and|oder|or|sowie)\b)\s*)+"
    return (
        re.search(before + _spaced(name) + r"\s+" + earlier + re.escape(last) + after, haystack)
        is not None
    )


def _spaced(needle: str) -> str:
    """A regex for this text that lets spacing vary, except between two digits."""
    out = re.escape(needle[0])
    for previous, char in zip(needle, needle[1:], strict=False):
        if char == " ":
            continue
        if not (previous.isdigit() and char.isdigit()):
            out += r"\s*"
        out += re.escape(char)
    return out


def display(value: object, question_type: str = "text") -> str:
    """The value as it should be shown and exported.

    Dates are canonicalised to ISO because that is what the rest of the
    application stores and what a date input accepts. Numbers keep the form they
    were found in — `12,05 mm` is how the document says it and reproducing that
    is part of being able to check the finding against the page.
    """
    raw = _flatten(value)
    if (question_type or "").lower() == "date":
        parsed = as_date(raw)
        return parsed.isoformat() if parsed else raw
    return _SPACE.sub(" ", raw).strip()


def _words_as_digits(text: str) -> str:
    return _NUMBER_WORD.sub(lambda m: _NUMBER_WORDS[m.group(0).lower()], text)


def plain_numbers(text: str) -> str:
    """The text with each number in it written one way: `1'234,50` as `1234.5`.

    A single separator with one to three digits before it and exactly three after
    can mean either thing: `1,234` is a thousand in one document and a little
    over one in another. It is left as written, never guessed. So is anything
    that is not shaped like a number, `12.03.2026` among them.
    """
    return _NUMBER_TOKEN.sub(lambda m: _plain_number(m.group(0)), text.translate(_DASHES))


def _plain_number(token: str) -> str:
    text = token.replace("’", "'")
    if re.fullmatch(r"[1-9]\d{0,2}[.,]\d{3}", text):
        return token
    for thousands, decimal in (("'", "[.,]"), (r"\.", ","), (",", r"\.")):
        grouped = re.fullmatch(rf"(\d{{1,3}}(?:{thousands}\d{{3}})+)(?:{decimal}(\d+))?", text)
        # One group and no decimals is the ambiguous form, except after an
        # apostrophe, which is never a decimal separator.
        if grouped and (thousands == "'" or grouped[2] or len(grouped[1]) > 7):
            whole, fraction = re.sub(r"\D", "", grouped[1]), grouped[2] or ""
            break
    else:
        simple = re.fullmatch(r"(\d*)(?:[.,](\d+))?", text)
        if not simple:
            return token
        whole, fraction = simple[1], simple[2] or ""
    whole, short = whole.lstrip("0") or "0", fraction.rstrip("0")
    if len(short) == 3 and len(fraction) > 3:  # `1.2340` is clear, `1.234` is not
        short = fraction
    return f"{whole}.{short}" if short else whole


def as_date(raw: str) -> date | None:
    text = (raw or "").strip()
    if not text:
        return None
    for form in _DATE_FORMS:
        try:
            return datetime.strptime(text, form).date()
        except ValueError:
            continue
    # A date embedded in a sentence: find a date-shaped run and retry on it.
    found = re.search(r"\d{1,4}[-./]\d{1,2}[-./]\d{2,4}", text)
    if found and found.group(0) != text:
        return as_date(found.group(0))
    return None


def as_boolean(raw: str) -> bool | None:
    folded = (raw or "").strip().casefold()
    if folded in _TRUE:
        return True
    if folded in _FALSE:
        return False
    return None


def _flatten(value: object) -> str:
    """One string out of whatever a value arrived as, cleaned.

    Cleaned here and not only at the parse boundary, because two of the three
    ways a value reaches this function skip that boundary entirely: the model
    returns one, and a person types example numbers into the pattern form. A
    zero-width space in either would make an identical identifier normalise to a
    different key and show up as a second card.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list | tuple):
        return " ".join(_flatten(v) for v in value).strip()
    return clean_line(str(value))


def _number_key(raw: str) -> str:
    """The whole measured value, with only its spelling evened out.

    `12,05 mm` and `12.05mm` are one value. The unit stays, in its own case
    because `mW` is not `MW`, and so does everything else: `10-20 mm`, `M8 x 45`
    and `< 12 mm` each say more than the first number in them.
    """
    if not re.search(r"\d", raw):
        raw = _words_as_digits(raw)
    if not re.search(r"\d", raw):
        return ""
    plain = plain_numbers(raw).strip(_NUMBER_EDGES)
    # Spacing goes, except between two digits: `1 234` may be one number or two.
    return re.sub(r"(?<!\d) | (?!\d)", "", plain)


def deaccent(text: str) -> str:
    """Fold accents, keeping German umlauts readable as their base letters.

    A source that arrived through a system that stripped diacritics should still
    deduplicate against one that kept them — "ausserhalb" and "außerhalb" are
    the same word to anybody reading the report.
    """
    expanded = text.replace("ß", "ss")
    decomposed = unicodedata.normalize("NFKD", expanded)
    return "".join(c for c in decomposed if not unicodedata.combining(c))
