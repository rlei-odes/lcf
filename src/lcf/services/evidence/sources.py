"""Evidence Desk sources: uploading, parsing, chunking, attachments, and image harvesting."""

import asyncio
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from loguru import logger
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

import lcf.storage as storage
from lcf.core.config import settings
from lcf.core.db import session as db_session
from lcf.ingest import chunk as chunking
from lcf.ingest import images as image_tools
from lcf.ingest import language as lang
from lcf.ingest import mail, parse
from lcf.ingest.text import clean, clean_line
from lcf.models.tables import EvidenceAsset, EvidenceChunk, EvidenceSource
from lcf.services import jobs
from lcf.services.evidence.cases import NotFound, Refused, get_case, touch


async def add_file(
    session: AsyncSession,
    case_id: UUID,
    data: bytes,
    filename: str,
    media_type: str = "",
    parent_id: UUID | None = None,
) -> EvidenceSource:
    """Store a dropped file and queue its parse.

    The bytes are stored **before** anything is parsed, which is the same order
    intake takes a paste in and for the same reason: material must never be lost
    to a parser that failed. A source that will not parse is still a file a person
    can download and read.
    """
    await get_case(session, case_id)
    limit = settings().ingest_max_file_mb * 1024 * 1024
    if len(data) > limit:
        raise Refused(
            f"{filename or 'that file'} is {len(data) // (1024 * 1024)} MB; "
            f"the limit is {settings().ingest_max_file_mb} MB."
        )
    if not data:
        raise Refused(f"{filename or 'that file'} is empty.")

    digest = hashlib.sha256(data).hexdigest()
    source = EvidenceSource(
        id=uuid4(),
        case_id=case_id,
        parent_id=parent_id,
        kind="image" if parse.is_image(media_type, filename) else "file",
        filename=clean_line(filename) or "upload",
        media_type=media_type or "",
        size_bytes=len(data),
        sha256=digest,
        status="repeat" if await _already_here(session, case_id, digest) else "queued",
    )
    # Stored either way. A repeat is still a file somebody dropped in, and the
    # one thing they may want from it is to download it and see that it is the
    # same file.
    source.uri = await asyncio.to_thread(
        _store, case_id, source.id, filename or "upload", data, media_type
    )
    session.add(source)
    await touch(session, case_id)
    await session.flush()
    return source


async def _already_here(session: AsyncSession, case_id: UUID, digest: str) -> bool:
    """Are these exact bytes in this case already?

    The same rule images have had since the start, applied one level up. Dropping
    a `.eml` in brings its attachments as sources of their own, so dropping one
    of those in directly as well is the ordinary way a case ends up holding one
    document twice — and every finding in it reported twice, from two places that
    look identical.

    Only non-repeats count, so three copies all point at the first rather than
    forming a chain.
    """
    return bool(
        await session.scalar(
            select(EvidenceSource.id)
            .where(
                EvidenceSource.case_id == case_id,
                EvidenceSource.sha256 == digest,
                EvidenceSource.status != "repeat",
            )
            .limit(1)
        )
    )


async def add_paste(session: AsyncSession, case_id: UUID, text: str) -> EvidenceSource:
    """Store pasted text as a source. Parsed inline: there is nothing slow in it."""
    await get_case(session, case_id)
    body = clean(text).strip()
    if not body:
        raise Refused("Nothing was pasted: the box was empty.")

    raw = body.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    repeat = await _already_here(session, case_id, digest)
    source = EvidenceSource(
        id=uuid4(),
        case_id=case_id,
        kind="paste",
        filename="",
        media_type="text/plain",
        size_bytes=len(raw),
        sha256=digest,
        status="repeat" if repeat else "queued",
    )
    session.add(source)
    await session.flush()
    if not repeat:
        await _absorb(session, source, raw)
    await touch(session, case_id)
    return source


def _store(
    case_id: UUID, source_id: UUID, filename: str, data: bytes, media_type: str
) -> str | None:
    """Keep the original bytes, or carry on without them.

    Storage failing must not cost the parse. The text and the chunks are what the
    desk works on; the original is for a person to download and for a re-parse
    later, so a missing store degrades the feature rather than blocking it.
    """
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", filename or "upload")[:120] or "upload"
    key = f"evidence/{case_id}/{source_id}/{safe}"
    try:
        return storage.put(
            settings().s3_bucket_uploads, key, data, media_type or "application/octet-stream"
        )
    except storage.StorageError as exc:
        logger.warning("could not store {}: {}", filename, exc)
        return None


@jobs.handler("parse_source")
async def parse_source_job(document_id: UUID | None, scope: str | None, progress) -> dict:
    """Job entry point. `scope` is the source to parse.

    Fetches bytes and parses/chunks them off the event loop with no DB session
    held open, then writes the results in a short transaction.
    """
    del document_id
    source_id = UUID(str(scope))
    async with db_session() as s:
        source = await s.get(EvidenceSource, source_id)
        if source is None:
            raise NotFound(f"no source {scope}")
        uri = source.uri
        label = source.label
        kind = source.kind
        filename = source.filename
        media_type = source.media_type

    if progress is not None:
        await progress.start(1, f"Reading {label}…")
    if not uri:
        raise Refused("that file was never stored, so it cannot be read back")
    data = await asyncio.to_thread(storage.fetch, uri)

    preparsed = None
    if kind != "image" and not parse.is_image(media_type, filename):
        preparsed = await asyncio.to_thread(
            _parse_and_chunk, data, filename, media_type, settings().ingest_parser
        )

    async with db_session() as s:
        source = await s.get(EvidenceSource, source_id)
        if source is None:
            raise NotFound(f"no source {scope}")
        outcome = await _absorb(s, source, data, progress=progress, preparsed=preparsed)
    return outcome


@dataclass
class _ParsedBundle:
    parsed: parse.Parsed | None = None
    chunks: list | None = None
    language: str | None = None
    language_confidence: float | None = None
    error: str | None = None


def _parse_and_chunk(data: bytes, filename: str, media_type: str, parser: str) -> _ParsedBundle:
    """Run CPU-heavy parsing, language detection, and chunking synchronously in a worker thread."""
    try:
        parsed = parse.parse(data, filename, media_type, parser=parser)
    except parse.ParseFailed as exc:
        return _ParsedBundle(error=str(exc))
    except Exception as exc:  # noqa: BLE001 — a parser crash is a failed source
        logger.exception("source {} crashed the parser", filename)
        return _ParsedBundle(error=f"{type(exc).__name__}: {exc}")

    detected, confidence = lang.detect(parsed.text)
    chunks = chunking.chunk_source(parsed, budget=settings().ingest_chunk_chars)
    return _ParsedBundle(
        parsed=parsed, chunks=chunks, language=detected, language_confidence=confidence
    )


async def _absorb(
    session: AsyncSession,
    source: EvidenceSource,
    data: bytes,
    progress=None,
    preparsed: _ParsedBundle | None = None,
) -> dict:
    """Parse one source, chunk it, harvest its images, recurse into attachments.

    The one function that turns bytes into material a question can be asked of.
    Every failure here is recorded **on the source** rather than raised, because
    one unreadable file among eight must not fail the other seven — and the
    person needs to be told which one it was.
    """
    case_id = source.case_id
    chosen = settings().ingest_parser

    if source.kind == "image" or parse.is_image(source.media_type, source.filename):
        found = await _harvest(session, case_id, source, [_as_image(source, data)])
        source.status = "parsed"
        source.text = ""
        source.pages = 0
        source.parser = "image"
        await session.flush()
        return {"images": found, "chunks": 0}

    bundle = preparsed or await asyncio.to_thread(
        _parse_and_chunk, data, source.filename, source.media_type, chosen
    )
    if bundle.error is not None or bundle.parsed is None:
        source.status = "failed"
        source.error = bundle.error
        await session.flush()
        logger.info("source {} could not be parsed: {}", source.id, bundle.error)
        return {"error": bundle.error}

    parsed = bundle.parsed
    chunks = bundle.chunks or []
    source.text = parsed.text
    source.pages = parsed.pages
    source.status = "parsed"
    source.error = None
    source.parser = "docling" if "parsed with docling" in parsed.notes else "builtin"
    if not source.language_set:
        source.language = bundle.language
        source.language_confidence = bundle.language_confidence
    source.sender = parsed.sender
    source.sender_name = parsed.sender_name
    source.sender_domain = mail.domain_of(parsed.sender)
    source.sent_at = parsed.sent_at if isinstance(parsed.sent_at, datetime) else None
    source.subject = parsed.subject
    source.meta = (parsed.meta or {}) | ({"notes": parsed.notes} if parsed.notes else {})

    await session.execute(delete(EvidenceChunk).where(EvidenceChunk.source_id == source.id))
    for piece in chunks:
        session.add(
            EvidenceChunk(
                source_id=source.id,
                seq=piece.seq,
                text=piece.text,
                char_from=piece.char_from,
                char_to=piece.char_to,
                page_from=piece.page_from,
                page_to=piece.page_to,
                path=piece.heading_trail or None,
                kind=piece.kind,
                meta=piece.meta or None,
            )
        )
    await session.flush()

    found = await _harvest(session, case_id, source, parsed.images)
    attached = await _recurse(session, case_id, source, parsed.attachments, progress)
    await touch(session, case_id)

    return {
        "chunks": len(chunks),
        "images": found,
        "attachments": attached,
        "language": source.language,
    }


def _as_image(source: EvidenceSource, data: bytes):
    return parse.Image(data=data, name=source.filename, media_type=source.media_type or "image/png")


async def _recurse(
    session: AsyncSession,
    case_id: UUID,
    parent: EvidenceSource,
    attachments: list,
    progress,
) -> int:
    """Turn a mail's attachments into sources of their own.

    Parented to the mail and inheriting its sender, which is how the measurement
    PDF that came with the complaint gets attributed correctly without anybody
    restating where it came from.
    """
    made = 0
    for attachment in attachments:
        try:
            child = await add_file(
                session,
                case_id,
                attachment.data,
                attachment.filename,
                attachment.media_type,
                parent_id=parent.id,
            )
        except Refused as exc:
            logger.info("attachment {} skipped: {}", attachment.filename, exc)
            continue
        child.sender = parent.sender
        child.sender_name = parent.sender_name
        child.sender_domain = parent.sender_domain
        child.sent_at = parent.sent_at
        await session.flush()
        # An attachment whose bytes are already in the case is listed and left
        # alone, same as any other repeat. This is the common direction of it:
        # the measurement report dropped in first, then the mail it came with.
        if not child.counts:
            continue
        if progress is not None:
            await progress.step(f"Reading {child.label}…")
        await _absorb(session, child, attachment.data)
        made += 1
    return made


async def _harvest(
    session: AsyncSession, case_id: UUID, source: EvidenceSource, found: list
) -> int:
    """Store the images a source yielded, minus duplicates and furniture."""
    if not found:
        return 0

    seen = set(
        await session.scalars(select(EvidenceAsset.sha256).where(EvidenceAsset.case_id == case_id))
    )
    harvest = await asyncio.to_thread(image_tools.harvest, found, seen)

    for image in harvest.images:
        uri = await asyncio.to_thread(
            _store, case_id, source.id, f"{image.sha256[:16]}.img", image.data, image.media_type
        )
        if uri is None:
            continue
        thumb = await asyncio.to_thread(
            _store,
            case_id,
            source.id,
            f"{image.sha256[:16]}.thumb.webp",
            image.thumbnail,
            "image/webp",
        )
        session.add(
            EvidenceAsset(
                case_id=case_id,
                source_id=source.id,
                sha256=image.sha256,
                uri=uri,
                thumb_uri=thumb,
                media_type=image.media_type,
                width=image.width,
                height=image.height,
                size_bytes=image.size_bytes,
                page=image.page,
            )
        )
    await session.flush()

    if harvest.dropped:
        note = dict(source.meta or {})
        note["images_dropped"] = harvest.note()
        source.meta = note
    return len(harvest.images)


async def sources_of(session: AsyncSession, case_id: UUID) -> list[EvidenceSource]:
    """Everything in the pile, parents before the attachments they carried."""
    rows = list(
        await session.scalars(
            select(EvidenceSource)
            .where(EvidenceSource.case_id == case_id)
            .order_by(EvidenceSource.created_at)
        )
    )
    by_parent: dict[UUID | None, list[EvidenceSource]] = {}
    for row in rows:
        by_parent.setdefault(row.parent_id, []).append(row)

    out: list[EvidenceSource] = []

    def walk(parent: UUID | None) -> None:
        for row in by_parent.get(parent, []):
            out.append(row)
            walk(row.id)

    walk(None)
    # Anything whose parent was removed would otherwise vanish from the list.
    placed = {row.id for row in out}
    out.extend(row for row in rows if row.id not in placed)
    return out


async def get_source(session: AsyncSession, source_id: UUID) -> EvidenceSource:
    source = await session.get(EvidenceSource, source_id)
    if source is None:
        raise NotFound(f"no source {source_id}")
    return source


@dataclass
class Removed:
    """What dropping a source left behind, for the caller to act on once the
    transaction is closed."""

    case_id: UUID
    promoted: UUID | None = None


async def remove_source(session: AsyncSession, source_id: UUID) -> Removed:
    source = await get_source(session, source_id)
    case_id, digest, was_real = source.case_id, source.sha256, source.counts
    # Its images go with it. A promoted copy below harvests them again.
    await session.execute(delete(EvidenceAsset).where(EvidenceAsset.source_id == source_id))
    await session.delete(source)
    await session.flush()

    # Removing the copy that was being read promotes the next one. Otherwise a
    # case that holds a document twice loses it entirely when the first is
    # dropped, while still listing the second as a repeat of nothing.
    #
    # Parsing it is the caller's to queue: enqueueing here starts a job that
    # reads the source before this session has committed its promotion.
    promoted: UUID | None = None
    if was_real and digest:
        heir = await session.scalar(
            select(EvidenceSource)
            .where(
                EvidenceSource.case_id == case_id,
                EvidenceSource.sha256 == digest,
                EvidenceSource.status == "repeat",
            )
            .order_by(EvidenceSource.created_at)
            .limit(1)
        )
        if heir is not None:
            heir.status = "queued"
            await session.flush()
            promoted = heir.id

    await touch(session, case_id)
    return Removed(case_id, promoted)


async def set_language(session: AsyncSession, source_id: UUID, code: str) -> EvidenceSource:
    """Override a wrong detection.

    `language_set` is what stops a re-parse putting the detector's answer back.
    A two-line note is exactly the input any detector gets wrong, and a wrong
    stemmer silently makes a question look unanswerable.
    """
    source = await get_source(session, source_id)
    chosen = (code or "").strip().lower()
    if chosen not in lang.SUPPORTED:
        raise Refused(f"{code!r} is not a language the ranker has a stemmer for")
    source.language = chosen
    source.language_confidence = None
    source.language_set = True
    await session.flush()
    return source


async def chunks_of(session: AsyncSession, source_id: UUID) -> list[EvidenceChunk]:
    return list(
        await session.scalars(
            select(EvidenceChunk)
            .where(EvidenceChunk.source_id == source_id)
            .order_by(EvidenceChunk.seq)
        )
    )


async def case_chunks(session: AsyncSession, case_id: UUID) -> list[EvidenceChunk]:
    """Every chunk in the case, in a stable order: by source, then by position."""
    return list(
        await session.scalars(
            select(EvidenceChunk)
            .join(EvidenceSource, EvidenceChunk.source_id == EvidenceSource.id)
            .where(EvidenceSource.case_id == case_id)
            .order_by(EvidenceSource.created_at, EvidenceChunk.seq)
        )
    )


async def chunk_counts(session: AsyncSession, case_id: UUID) -> dict[UUID, int]:
    """How many passages each source yielded.

    Queried rather than reached through `source.chunks`: the templates render
    under an async session, where touching a lazy relationship raises instead of
    loading, and a count is all the gather panel wants.
    """
    rows = await session.execute(
        select(EvidenceChunk.source_id, func.count())
        .join(EvidenceSource, EvidenceChunk.source_id == EvidenceSource.id)
        .where(EvidenceSource.case_id == case_id)
        .group_by(EvidenceChunk.source_id)
    )
    return {source_id: int(n) for source_id, n in rows.all()}


async def counts(session: AsyncSession, case_id: UUID) -> tuple[int, int]:
    """How many sources parsed, and how many chunks they made."""
    row = await session.execute(
        select(
            func.count(func.distinct(EvidenceSource.id)),
            func.count(EvidenceChunk.id),
        )
        .select_from(EvidenceSource)
        .outerjoin(EvidenceChunk, EvidenceChunk.source_id == EvidenceSource.id)
        .where(EvidenceSource.case_id == case_id, EvidenceSource.status == "parsed")
    )
    sources, chunks = row.one()
    return int(sources or 0), int(chunks or 0)
