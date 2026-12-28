"""Score what `run.py` kept, against the labels as they are now.

    python -m evals.evidence.report before.json after.json [--detail]

Each file is a column of counts per run. Questions whose outcome differs between
the files, or between the runs of one, are listed below.
"""

import json
import sys
from collections import Counter
from pathlib import Path

from ruamel.yaml import YAML

from evals.evidence.score import OFFER_OUTCOMES, VALUE_OUTCOMES, score

LABELS = Path(__file__).parent / "labels"


def scored(report: dict) -> list[dict]:
    """Per run, `(case, key)` to the question's type and score."""
    out: dict[int, dict] = {}
    for run in report["runs"]:
        text = (LABELS / f"{run['case']}.yaml").read_text(encoding="utf-8")
        questions = {q["key"]: q for q in YAML(typ="safe").load(text)["questions"]}
        for got in run["questions"]:
            q = questions[got["key"]]
            raw = [r["value"] for r in got["raw"]]
            entry = score(q, got["offered"], raw, run["passages"], got["read"])
            out.setdefault(run["run"], {})[run["case"], got["key"]] = (q["type"], entry)
    return [out[n] for n in sorted(out)]


def outcome(entry: dict) -> str:
    values = Counter(o for _, o in entry["values"])
    extra = Counter(o for _, o in entry["offers"] if o not in ("correct", "lumped"))
    return ", ".join(f"{n} {o}" for o, n in [*values.items(), *extra.items()]) or "nothing offered"


def main() -> None:
    names = [a for a in sys.argv[1:] if not a.startswith("--")] or sys.exit(__doc__)
    reports = [json.loads(Path(n).read_text(encoding="utf-8")) for n in names]
    files = [scored(r) for r in reports]

    for name, report in zip(names, reports, strict=True):
        meta, runs = report["meta"], report["runs"]
        failed = sum(r["failed"] for r in runs)
        calls = sum(q["calls"] for r in runs for q in r["questions"])
        print(f"{Path(name).stem}: {meta['model']}, code {meta['code']} {meta['code_sha256']},"
              f" top_k {meta['top_k']}, {calls} calls, {failed} failed")  # fmt: skip

    kinds = sorted({kind for runs in files for run in runs for kind, _ in run.values()})
    for kind in ["all", *kinds]:
        print(f"\n{kind}")
        for title, outcomes in (("values", VALUE_OUTCOMES), ("offered", OFFER_OUTCOMES)):
            for name in outcomes:
                cells = [
                    "/".join(str(_count(run, kind, name, title == "values")) for run in runs)
                    for runs in files
                ]
                if any(set(c) - set("0/") for c in cells):
                    print(f"  {title:8}{name:12}" + "".join(f"{c:>12}" for c in cells))

    print("\ndiffering questions")
    for key in files[0][0]:
        cells = [[outcome(run[key][1]) for run in runs if key in run] for runs in files]
        if "--detail" in sys.argv or len({c for column in cells for c in column}) > 1:
            print(f"  {key[0]} {key[1]}")
            for name, runs, column in zip(names, files, cells, strict=True):
                for text, times in Counter(column).items():
                    shown = next(
                        [f"{v} ({o})" for v, o in run[key][1]["offers"]]
                        for run in runs
                        if key in run and outcome(run[key][1]) == text
                    )
                    print(f"      {Path(name).stem:10} {times}x {text}: {'; '.join(shown)[:200]}")


def _count(run: dict, kind: str, name: str, values: bool) -> int:
    part = "values" if values else "offers"
    return sum(o == name for k, e in run.values() if kind in ("all", k) for _, o in e[part])


if __name__ == "__main__":
    main()
