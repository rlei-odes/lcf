"""Do the labels match the material they describe? Needs no model.

    python evals/evidence/check_labels.py <dataset>/cases [A1 ...]

For every labelled value: its support is really in a passage, the desk could
hold it as an answer, and where the best passage carrying it ranks. A passage
ranked below LCF_EXTRACT_TOP_K is never read, whatever the model is like.
"""

import sys
from pathlib import Path

from ruamel.yaml import YAML

from lcf.core.config import settings
from lcf.ingest import chunk, parse, retrieval, values
from lcf.llm.quoting import quoted_in_full

LABELS = Path(__file__).parent / "labels"


def passages(case: Path, patterns: list[str]) -> tuple[list[str], list[str]]:
    """Every passage the desk would make of the labelled sources, and what it could not read."""
    texts: list[str] = []
    unread: list[str] = []

    def add(data: bytes, name: str, media_type: str = "") -> None:
        try:
            parsed = parse.parse(data, name, media_type)
        except parse.ParseFailed:
            unread.append(name)
            return
        budget = settings().ingest_chunk_chars
        texts.extend(c.text for c in chunk.chunk_source(parsed, budget))
        for attached in parsed.attachments:
            add(attached.data, attached.filename, attached.media_type)

    for pattern in patterns:
        if not pattern.startswith("request/") or ".." in pattern:
            raise SystemExit(f"{pattern}: only request/ may be shown to the extraction")
        for path in sorted(case.glob(pattern)):
            add(path.read_bytes(), path.name)
    return texts, unread


def check(label_file: Path, cases: Path) -> int:
    label = YAML(typ="safe").load(label_file.read_text(encoding="utf-8"))
    texts, unread = passages(cases / label["case"], label["sources"])
    top_k = settings().extract_top_k
    print(f"{label['case']}: {len(texts)} passages, {len(set(texts))} distinct, top {top_k} read")
    if unread:
        print(f"  not readable: {', '.join(unread)}")

    problems = 0
    for q in label["questions"]:
        ranked = retrieval.rank(q["prompt"], texts, label["language"], top_k=len(texts))
        for value in q["values"]:
            name = (value.get("accept") or [value["support"]])[0]
            notes = []
            carrying = {i for i, text in enumerate(texts) if quoted_in_full(value["support"], text)}
            if value.get("readable", True) != bool(carrying):
                notes.append("PROBLEM support and `readable` disagree")
                problems += 1
            held = [
                v for v in value.get("accept", []) if values.fits(v, q["type"], q.get("options"))
            ]
            if value.get("accept") and not held:
                notes.append("PROBLEM no accepted spelling fits the question's type")
                problems += 1
            if carrying and held:
                if not any(values.appears_in(v, value["support"], q["type"]) for v in held):
                    notes.append("dropped by the value-in-quote check however it is answered")
            place = next((r.rank for r in ranked if r.index in carrying), None)
            if place and place > top_k:
                notes.append("never read")
            status = value.get("status", "current")
            print(
                f"  {q['key']:16} {name[:34]:34} {status:10} rank {place or '-':>2}",
                "; ".join(notes),
            )
        if not q["values"]:
            print(f"  {q['key']:16} {'(not stated)':34}")
    return problems


if __name__ == "__main__":
    cases_dir, *wanted = sys.argv[1:] or sys.exit(__doc__)
    files = [LABELS / f"{w}.yaml" for w in wanted] or sorted(LABELS.glob("*.yaml"))
    sys.exit(1 if sum(check(f, Path(cases_dir)) for f in files) else 0)
