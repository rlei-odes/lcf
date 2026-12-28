"""Command line entry points.

`walkthrough` is the milestone from ARCHITECTURE §14 step 3: drive a 4D report from
creation to a clean quality gate with hand-written content and no model involved.
If that stops working, the deterministic core is broken — and finding out here is
far cheaper than finding out through an LLM.
"""

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from lcf.core.db import session
from lcf.core.text import count
from lcf.engine.state import Status, document_state, ordered_sections, section_state
from lcf.services import assessment, auth, doc_types, documents
from lcf.spec import loader
from lcf.spec.linter import SpecInvalid, lint

REPO = Path(__file__).resolve().parents[2]
EXAMPLES = REPO / "docs/examples"
DEFAULT_SPEC = EXAMPLES / "4d-report.yaml"
DEFAULT_CONTENT = EXAMPLES / "4d-sample-content.yaml"

# What `seed` publishes. The 8D is deliberately not here: it is the stress test
# for the spec model, and 22 KB of it in a fresh installation's type list is
# clutter rather than a demonstration. Publish it by hand when that is the point.
SEED_SPECS = ("4d-report.yaml", "product-specification.yaml")

_ICON = {
    Status.BLOCKED: "⊘",
    Status.EMPTY: "·",
    Status.NEEDS_INPUT: "!",
    Status.DRAFTED: "◐",
    Status.COMPLETE: "✓",
    Status.STALE: "~",
}


def _read_yaml(path: Path) -> Any:
    return YAML(typ="safe").load(path.read_text(encoding="utf-8"))


def cmd_lint(args) -> int:
    spec = loader.load(args.path)
    errors = lint(spec)
    if errors:
        print(f"{spec.id} v{spec.version}: {count(len(errors), 'problem')}")
        for error in errors:
            print(f"  ✗ {error}")
        return 1
    sections = len(spec.sections)
    requirements = sum(len(s.requirements) for s in spec.sections)
    questions = sum(len(s.questions) for s in spec.sections)
    print(
        f"{spec.id} v{spec.version} OK: {sections} sections, {questions} questions, "
        f"{requirements} requirements, {len(spec.quality_criteria)} quality criteria"
    )
    return 0


def cmd_roundtrip(args) -> int:
    """Parse → dump → parse, and assert the model survives."""
    original = loader.load(args.path)
    reloaded = loader.parse(loader.dump(original))
    same = original == reloaded
    print(f"{original.id}: round-trip {'OK' if same else 'FAILED'}")
    return 0 if same else 1


def cmd_buckets(args) -> int:
    import lcf.storage as storage

    print(f"  store: {storage.store().describe()}")
    for name, state in storage.ensure_buckets().items():
        print(f"  {name:22} {state}")
    return 0


async def _publish(path: Path) -> tuple[str, int]:
    spec = loader.load(path)
    async with session() as s:
        try:
            await doc_types.publish(s, spec)
            print(f"published {spec.id} v{spec.version}")
        except doc_types.VersionExists:
            print(f"{spec.id} v{spec.version} already published: reusing it")
    return spec.id, spec.version


def cmd_publish(args) -> int:
    try:
        asyncio.run(_publish(Path(args.path)))
    except SpecInvalid as exc:
        print("spec is invalid:", file=sys.stderr)
        for error in exc.errors:
            print(f"  ✗ {error}", file=sys.stderr)
        return 1
    return 0


async def _seed() -> int:
    for name in SEED_SPECS:
        await _publish(EXAMPLES / name)

    print("\nSomething to paste into a new document's intake box:")
    for name in sorted(p.name for p in EXAMPLES.glob("*-intake-notes.md")):
        print(f"  {EXAMPLES.relative_to(REPO) / name}")
    return 0


def cmd_seed(args) -> int:
    """Publish the example document types into an empty database.

    Idempotent, because `_publish` already reuses a version that exists — running
    it against a database that has them is a no-op, not a second copy.

    A command rather than something startup does: a real installation should not
    quietly acquire demo document types because it was started.
    """
    try:
        return asyncio.run(_seed())
    except SpecInvalid as exc:
        print("spec is invalid:", file=sys.stderr)
        for error in exc.errors:
            print(f"  ✗ {error}", file=sys.stderr)
        return 1


def _print_states(states) -> None:
    for state in states:
        detail = ""
        if state.blocked_by:
            detail = f"waiting on {', '.join(state.blocked_by)}"
        elif state.missing_answers:
            detail = f"{count(len(state.missing_answers), 'question')} unanswered"
        elif state.failures:
            detail = f"{count(len(state.failures), 'check')} failing"
        print(f"  {_ICON[state.status]} {state.key:18} {state.status:12} {detail}")


async def _walkthrough(spec_path: Path, content_path: Path) -> int:
    doc_type_key, version = await _publish(spec_path)
    content = _read_yaml(content_path)
    spec = loader.load(spec_path)

    async with session() as s:
        document = await documents.create(
            s, doc_type_key, content.get("document_title", "Untitled"), version
        )
    print(f"\ncreated document {document.id}\n")

    async with session() as s:
        view = await documents.view(s, document.id)
        print("initial state")
        _print_states(document_state(view))

    print("\nfilling sections in dependency order\n")
    for key in ordered_sections(spec):
        supplied = content.get("sections", {}).get(key, {})
        async with session() as s:
            if supplied.get("answers"):
                await documents.set_answers(s, document.id, key, supplied["answers"])
            for block_key, value in (supplied.get("blocks") or {}).items():
                await documents.set_block(s, document.id, key, block_key, value)

        async with session() as s:
            view = await documents.view(s, document.id)
            state = section_state(view, key)
            if state.can_complete:
                await documents.mark_complete(s, document.id, key)

        async with session() as s:
            view = await documents.view(s, document.id)
            state = section_state(view, key)
            note = "" if not state.failures else f"  ← {state.failures[0].reason}"
            print(f"  {_ICON[state.status]} {key:18} {state.status}{note}")

    print("\nfinal state")
    async with session() as s:
        view = await documents.view(s, document.id)
        _print_states(document_state(view))

    print("\nquality gate")
    async with session() as s:
        report = await assessment.report_for(s, document.id)
    print("  " + assessment.format_report(report).replace("\n", "\n  "))

    # Editing a completed section names what was built on it and asks — it does not
    # inflict staleness (DESIGN §14.2).
    print("\nediting a completed section (d2_problem)")
    async with session() as s:
        result = await documents.set_block(
            s,
            document.id,
            "d2_problem",
            "detection",
            "Detected at the customer's incoming inspection. Our final inspection is visual only.",
        )
    print(f"  revision {result.revision_seq} appended")
    if result.dependents:
        print(f"  built on this: {', '.join(result.dependents)}. Still valid?")

    print("\nblame for d2_problem.detection")
    async with session() as s:
        for rev in await documents.revisions(s, document.id, "d2_problem", "detection"):
            preview = " ".join(str(rev.value["v"]).split())[:58]
            print(f"  r{rev.seq}  {rev.author:8} {rev.actor:8} {preview}…")

    return 0 if report.blockers == [] else 1


def cmd_serve(args) -> int:
    import uvicorn

    from lcf.core.config import settings

    s = settings()
    uvicorn.run(
        "lcf.web.app:app",
        host=args.host or s.host,
        port=args.port or s.port,
        reload=args.reload,
        # Watch the package, not the working directory. The default is the
        # directory the command was run from, which here also means .venv — so
        # the reloader registers a watch per directory across every installed
        # dependency, and a `pip install` mid-session restarts the server.
        # Naming the package instead also means --reload behaves the same
        # wherever it is run from.
        reload_dirs=[str(Path(__file__).resolve().parent)] if args.reload else None,
        log_level=s.log_level.lower(),
    )
    return 0


def cmd_walkthrough(args) -> int:
    return asyncio.run(_walkthrough(Path(args.spec), Path(args.content)))


def _prompt_password() -> str:
    env_pw = os.environ.get("LCF_PASSWORD")
    if env_pw:
        return env_pw
    pw = getpass.getpass("Password (at least 12 characters): ")
    confirm = getpass.getpass("Confirm password: ")
    if pw != confirm:
        print("Passwords do not match.", file=sys.stderr)
        raise SystemExit(1)
    return pw


async def _add_user(
    username: str, display_name: str, password: str, *, is_admin: bool, is_rule_builder: bool
) -> int:
    async with session() as s:
        user = await auth.create_local_user(
            s,
            username,
            password,
            display_name,
            is_admin=is_admin,
            is_rule_builder=is_rule_builder,
        )
        print(f"created local user {user.username} ({user.id})")
    return 0


def cmd_add_user(args) -> int:
    try:
        password = _prompt_password()
        return asyncio.run(
            _add_user(
                args.username,
                args.display_name,
                password,
                is_admin=args.admin,
                is_rule_builder=args.rule_builder,
            )
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


async def _reset_password(username: str, password: str) -> int:
    async with session() as s:
        ok = await auth.reset_local_password_by_username(s, username, password)
    if not ok:
        print(f"no local account named {username!r}", file=sys.stderr)
        return 1
    print(f"password reset for {username} (existing sessions revoked)")
    return 0


def cmd_reset_password(args) -> int:
    try:
        password = _prompt_password()
        return asyncio.run(_reset_password(args.username, password))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lcf", description="Lancy Content Flow")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("lint", help="validate a spec file")
    p.add_argument("path")
    p.set_defaults(func=cmd_lint)

    p = sub.add_parser("roundtrip", help="check a spec survives YAML round-trip")
    p.add_argument("path")
    p.set_defaults(func=cmd_roundtrip)

    p = sub.add_parser("publish", help="publish a spec to the database")
    p.add_argument("path")
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("seed", help="publish the example document types")
    p.set_defaults(func=cmd_seed)

    p = sub.add_parser("buckets", help="create missing object storage buckets")
    p.set_defaults(func=cmd_buckets)

    p = sub.add_parser("serve", help="run the web application")
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--reload", action="store_true")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("walkthrough", help="drive a document end to end, no LLM")
    p.add_argument("--spec", default=str(DEFAULT_SPEC))
    p.add_argument("--content", default=str(DEFAULT_CONTENT))
    p.set_defaults(func=cmd_walkthrough)

    p = sub.add_parser("add-user", help="create a local user account")
    p.add_argument("username")
    p.add_argument("--display-name", default="")
    p.add_argument("--admin", action="store_true", help="grant administrator rights")
    p.add_argument("--rule-builder", action="store_true", help="grant rule-builder rights")
    p.set_defaults(func=cmd_add_user)

    p = sub.add_parser("reset-password", help="reset a local user's password")
    p.add_argument("username")
    p.set_defaults(func=cmd_reset_password)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
