"""Evidence Desk image assets: listing, decisions, labelling, and vision captioning."""

import asyncio
from datetime import UTC, datetime
from uuid import UUID

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import lcf.storage as storage
from lcf.core.config import settings
from lcf.core.db import session as db_session
from lcf.ingest import images as image_tools
from lcf.ingest.text import clean_line
from lcf.models.tables import EvidenceAsset, EvidenceSource
from lcf.services import jobs
from lcf.services.evidence.cases import NotFound, Refused, touch


async def assets_of(
    session: AsyncSession, case_id: UUID, status: str | None = None
) -> list[EvidenceAsset]:
    query = select(EvidenceAsset).where(EvidenceAsset.case_id == case_id)
    if status:
        query = query.where(EvidenceAsset.status == status)
    rows = list(await session.scalars(query.order_by(EvidenceAsset.created_at, EvidenceAsset.page)))

    # Which file each image came out of, resolved here rather than through the
    # relationship: a template renders after the session has gone, where a lazy
    # load raises. Same reason `chunk_counts` is a query.
    names = {
        source_id: filename
        for source_id, filename in await session.execute(
            select(EvidenceSource.id, EvidenceSource.filename).where(
                EvidenceSource.case_id == case_id
            )
        )
    }
    for row in rows:
        row.source_name = names.get(row.source_id, "") if row.source_id is not None else ""
        row.source_kind = _file_kind(row.source_name)
    return rows


def _file_kind(filename: str) -> str:
    """The short label for a file: pdf, docx, eml, or nothing recognisable."""
    _, _, ext = (filename or "").rpartition(".")
    if ext and ext != filename and 1 <= len(ext) <= 5:
        return ext.lower()
    return ""


async def get_asset(session: AsyncSession, asset_id: UUID) -> EvidenceAsset:
    asset = await session.get(EvidenceAsset, asset_id)
    if asset is None:
        raise NotFound(f"no image {asset_id}")
    return asset


async def decide_asset(session: AsyncSession, asset_id: UUID, status: str) -> EvidenceAsset:
    if status not in ("accepted", "dismissed", "pending"):
        raise Refused(f"{status!r} is not a decision")
    asset = await get_asset(session, asset_id)
    asset.status = status
    asset.decided_at = None if status == "pending" else datetime.now(UTC)
    await touch(session, asset.case_id)
    await session.flush()
    return asset


async def label_asset(session: AsyncSession, asset_id: UUID, label: str) -> EvidenceAsset:
    """What a person says an image shows, which always wins over the caption.

    The caption saved back unchanged is not a label: it is still the
    assistant's words, and the card should go on saying so.
    """
    asset = await get_asset(session, asset_id)
    text = clean_line(label or "") or None
    asset.label = None if text == clean_line(asset.caption or "") else text
    await session.flush()
    return asset


async def describe_asset(asset_id: UUID) -> None:
    """Caption one image, at a person's request.

    Not dismissed when the assistant calls it furniture, as the batch does: this
    is the image somebody chose to ask about. Raises `LLMUnavailable` or
    `LLMMalformed` from the call.
    """
    from lcf.llm.calls import caption_images

    async with db_session() as s:
        asset = await get_asset(s, asset_id)
        media_type = asset.media_type
    data = await asyncio.to_thread(asset_bytes, asset)
    if data is None:
        raise Refused("That image is no longer stored.")

    prepared = await asyncio.to_thread(image_tools.for_call, data, media_type)
    captions = await caption_images([prepared])
    if not captions:
        return
    async with db_session() as s:
        asset = await get_asset(s, asset_id)
        asset.caption = captions[0].caption


def asset_bytes(asset: EvidenceAsset, thumbnail: bool = False) -> bytes | None:
    uri = (asset.thumb_uri if thumbnail else asset.uri) or asset.uri
    if not uri:
        return None
    try:
        return storage.fetch(uri)
    except storage.StorageError as exc:
        logger.warning("could not read image {}: {}", asset.id, exc)
        return None


@jobs.handler("caption_assets")
async def caption_job(document_id: UUID | None, scope: str | None, progress) -> dict:
    """Caption every uncaptioned image in a case, in batches.

    Degrades rather than fails. An endpoint with no vision support refuses the
    whole batch, and the honest outcome is a tray of uncaptioned thumbnails with
    a note saying why — not a 500 in front of somebody who was looking at
    photographs. An image with no caption is still a usable finding.
    """
    del document_id
    from lcf.llm.calls import caption_images
    from lcf.llm.provider import LLMMalformed, LLMUnavailable

    case_id = UUID(str(scope))
    budget = max(settings().llm_max_images_per_call, 1)

    async with db_session() as s:
        # Dismissed images are excluded, not merely unshown. Describing one a
        # person has already dropped spends a call to produce a caption for a
        # card that is not on the tray, and it is how a dropped image appeared
        # to come back.
        pending = [
            a
            for a in await assets_of(s, case_id)
            if a.status != "dismissed" and not (a.caption or "").strip()
        ]

    loaded: list[tuple[UUID, bytes, str]] = []
    for asset in pending:
        data = await asyncio.to_thread(asset_bytes, asset)
        if data:
            shrunk, media_type = await asyncio.to_thread(
                image_tools.for_call, data, asset.media_type
            )
            loaded.append((asset.id, shrunk, media_type))

    if not loaded:
        return {"captioned": 0, "images": 0}

    batches = [loaded[i : i + budget] for i in range(0, len(loaded), budget)]
    if progress is not None:
        await progress.start(len(batches), f"Looking at {len(loaded)} images…")

    captioned = 0
    errors: list[str] = []
    limit = asyncio.Semaphore(settings().llm_concurrency)

    async def one(batch):
        async with limit:
            try:
                return await caption_images([(data, media) for _, data, media in batch])
            except (LLMUnavailable, LLMMalformed) as exc:
                return exc
            finally:
                if progress is not None:
                    await progress.step(f"Described {len(batch)} of {len(loaded)}")

    results = await asyncio.gather(*(one(batch) for batch in batches))

    async with db_session() as s:
        for batch, result in zip(batches, results, strict=True):
            if isinstance(result, Exception):
                errors.append(str(result))
                continue
            for caption in result:
                asset_id = batch[caption.n - 1][0]
                asset = await s.get(EvidenceAsset, asset_id)
                if asset is None:
                    continue
                asset.caption = caption.caption
                # An image the assistant says is a logo or a letterhead is
                # dismissed outright. The person can bring it back, and the
                # alternative is a tray where the evidence is on screen three.
                if not caption.evidence and asset.status == "pending":
                    asset.status = "dismissed"
                    asset.decided_at = datetime.now(UTC)
                captioned += 1

    return {"captioned": captioned, "images": len(loaded), "errors": errors}
