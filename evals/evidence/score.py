"""Scoring what a run offered against what the material says.

Imports nothing of the application: a scorer sharing its normalisation would
agree with its mistakes.
"""

# What can become of one labelled value, and of one offered value.
# `lumped` is several labelled values on one card, which a person can only accept
# or dismiss together.
VALUE_OUTCOMES = ("found", "lumped", "unreadable", "not_read", "dropped", "not_given")
OFFER_OUTCOMES = ("correct", "superseded", "lumped", "wrong", "duplicate")


def plain(text: str) -> str:
    return " ".join(str(text).split()).strip(" .,;:!?\"'„“”«»").casefold()


def matches(offered: str, value: dict) -> bool:
    """Is this offered value the labelled one, in any spelling that counts?"""
    text = plain(offered)
    if any(text == plain(spelling) for spelling in value.get("accept") or []):
        return True
    return any(all(w.casefold() in text for w in words) for words in value.get("contains") or [])


def score(
    question: dict, offered: list[str], raw: list[str], passages: list[str], read: list[int]
) -> dict:
    """One question of one run.

    `offered` are the cards, `raw` every value the model gave before any check,
    `passages` all the case was cut into, and `read` those this question read.
    """
    labels = question["values"]
    held = {o: [n for n, value in enumerate(labels) if matches(o, value)] for o in offered}
    values: list[tuple[int, str]] = []
    for n, value in enumerate(labels):
        if value.get("status") == "superseded":
            continue
        if any(hits == [n] for hits in held.values()):
            outcome = "found"
        elif any(n in hits for hits in held.values()):
            outcome = "lumped"
        elif not (carrying := carried_by(value, passages)):
            outcome = "unreadable"
        elif not carrying & set(read):
            outcome = "not_read"
        elif any(matches(r, value) for r in raw):
            outcome = "dropped"
        else:
            outcome = "not_given"
        values.append((n, outcome))

    offers: list[tuple[str, str]] = []
    seen: set[int] = set()
    for text in offered:
        hits = held[text]
        if not hits:
            outcome = "wrong"
        elif len(hits) > 1:
            outcome = "lumped"
        elif hits[0] in seen:
            outcome = "duplicate"
        else:
            seen.add(hits[0])
            status = labels[hits[0]].get("status")
            outcome = "superseded" if status == "superseded" else "correct"
        offers.append((text, outcome))
    return {"values": values, "offers": offers}


def carried_by(value: dict, passages: list[str]) -> set[int]:
    support = " ".join(value["support"].split()).casefold()
    return {n for n, text in enumerate(passages) if support in " ".join(text.split()).casefold()}
