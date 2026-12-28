"""Run the extraction over labelled cases and keep what it did. Calls the real model.

    python evals/evidence/run.py <dataset>/cases --out report.json [A1 ...] [--repeat 3]

Uses the model of the configured `.env` and nothing else of it: the database and
the file store are thrown away afterwards, and object storage is off. To score
another version of the application, put its `src` first on PYTHONPATH and point
LCF_ENV_FILE at the `.env`. `report.py` scores the result, so that a corrected
label costs no second run.
"""

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ruamel.yaml import YAML

HERE = Path(__file__).resolve().parent


def isolate(root: str) -> None:
    """Point the application at a scratch database and store, before it is imported."""
    os.environ["LCF_DB_URL"] = f"sqlite+aioturso:///{root}/eval.db"
    os.environ["LCF_STORAGE_DIR"] = f"{root}/storage"
    os.environ["LCF_S3_ENDPOINT"] = ""
    os.environ.setdefault("LCF_LOG_LEVEL", "WARNING")


async def one_run(label: dict, cases: Path, calls_seen: list) -> dict:
    from lcf.core.db import session
    from lcf.ingest.commands import Command
    from lcf.services import evidence, extraction
    from lcf.services.evidence.sources import parse_source_job

    async with session() as s:
        case_id = (await evidence.create_case(s, f"eval-{label['case']}-{time.time_ns()}")).id
    for pattern in label["sources"]:
        if not pattern.startswith("request/") or ".." in pattern:
            raise SystemExit(f"{pattern}: only request/ may be shown to the extraction")
        for path in sorted((cases / label["case"]).glob(pattern)):
            async with session() as s:
                source = await evidence.add_file(s, case_id, path.read_bytes(), path.name)
                source_id = source.id
            await parse_source_job(None, str(source_id), None)  # pyright: ignore[reportArgumentType]

    ids = {}
    async with session() as s:
        for q in label["questions"]:
            row = await evidence.add_question(
                s,
                case_id,
                q["prompt"],
                question_type=q["type"],
                multiple=q.get("multiple", False),
                options=q.get("options"),
            )
            await evidence.add_command(s, row.id, Command(kind="ask", ask=q["prompt"]))
            ids[q["key"]] = row.id

    calls_seen.clear()
    outcome = await extraction.run(case_id)
    if outcome["errors"]:
        print(f"  {len(outcome['errors'])} calls failed: {outcome['errors'][0]}", file=sys.stderr)

    async with session() as s:
        cards = {
            entry.question.id: [row.value for group in entry.groups for row in group.shown]
            for entry in await extraction.review(s, case_id)
        }
        passages = [c.text for c in await evidence.case_chunks(s, case_id)]

    out = []
    for q in label["questions"]:
        mine = [c for c in calls_seen if f"## The question\n\n{q['prompt']}" in c["system"]]
        raw = [entry for c in mine for entry in c["given"]]
        read = [n for n, text in enumerate(passages) if any(text in c["user"] for c in mine)]
        offered = cards[ids[q["key"]]]
        out.append(
            {"key": q["key"], "calls": len(mine), "read": read, "raw": raw, "offered": offered}
        )
    return {"passages": passages, "failed": len(outcome["errors"]), "questions": out}


def record_calls(seen: list) -> None:
    """Keep what each call was shown and gave, before the application checks it."""
    from lcf.llm import calls

    real = calls.complete_json

    async def recording(system, user, *args, **kwargs):
        completion = await real(system, user, *args, **kwargs)
        data = completion.data
        entries = data.get("answers") if "answers" in data else [data]
        given = [
            {"value": str(e.get("value") or ""), "quote": str(e.get("quote") or "")}
            for e in (entries or [])
            if data.get("found") and e.get("value")
        ]
        seen.append({"system": system, "user": user, "given": given})
        return completion

    calls.complete_json = recording


def provenance(labels: list[Path]) -> dict:
    import lcf
    from lcf.core.config import settings
    from lcf.llm.provider import prompt

    s = settings()
    source = Path(str(lcf.__file__)).parent
    code = hashlib.sha256()
    for path in sorted([*source.rglob("*.py"), *source.rglob("*.md")]):
        code.update(path.read_bytes())
    git = subprocess.run(
        ["git", "describe", "--always", "--dirty"],  # noqa: S607
        cwd=source,
        capture_output=True,
        text=True,
    )
    return {
        "code": git.stdout.strip() or "not a checkout",
        "code_sha256": code.hexdigest()[:12],
        "prompt_sha256": hashlib.sha256(prompt("answer_from_chunk").encode()).hexdigest()[:12],
        "labels_sha256": {p.stem: hashlib.sha256(p.read_bytes()).hexdigest()[:12] for p in labels},
        "model": s.llm_model,
        "temperature": s.llm_temperature,
        "top_k": s.extract_top_k,
        "chunk_chars": s.ingest_chunk_chars,
    }


async def run_all(files: list[Path], cases: Path, repeat: int, kind: str | None) -> list[dict]:
    from lcf.core.db import dispose

    seen: list = []
    record_calls(seen)
    out = []
    for path in files:
        label = YAML(typ="safe").load(path.read_text(encoding="utf-8"))
        label["questions"] = [q for q in label["questions"] if kind in (None, q["type"])]
        for n in range(1, repeat + 1):
            began = time.monotonic()
            result = await one_run(label, cases, seen)
            seconds = round(time.monotonic() - began, 1)
            print(f"{label['case']} run {n}: {len(seen)} calls in {seconds} s", flush=True)
            out.append({"case": label["case"], "run": n, "seconds": seconds} | result)
    await dispose()
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("cases", type=Path)
    ap.add_argument("only", nargs="*")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--type", help="ask only the questions of this type")
    args = ap.parse_intermixed_args()
    folder = HERE / "labels"
    files = [folder / f"{c}.yaml" for c in args.only] or sorted(folder.glob("*.yaml"))

    with tempfile.TemporaryDirectory(prefix="lcf-eval-") as root:
        isolate(root)
        from lcf.core.config import settings

        if not settings().db_url.startswith("sqlite") or settings().s3_endpoint:
            raise SystemExit("refusing to run on anything but a scratch database")
        import lcf

        project = Path(str(lcf.__file__)).parents[2]
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=project,
            check=True,
            capture_output=True,
        )
        meta = provenance(files)
        runs = asyncio.run(run_all(files, args.cases, args.repeat, args.type))

    report = {"meta": meta, "runs": runs}
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
