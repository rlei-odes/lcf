"""Database schema.

The one structural thing to notice: `Block` has no `value` column. A block's value
is its latest `Revision`, and revisions are append-only and always carry an author.
That is DESIGN invariant I expressed in the schema rather than in a rule someone
has to remember — there is no field for a model to write into.

Enum-ish columns are stored as plain strings. PostgreSQL enum types are painful to
alter, and the vocabularies here are validated by Pydantic on the way in anyway.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql.functions import FunctionElement

# JSONB on PostgreSQL, plain JSON on Turso. Serialised identically either way.
Json = JSON().with_variant(JSONB(), "postgresql")


class wall_clock(FunctionElement):
    """Statement time, not transaction time, for a column that orders rows.

    `CURRENT_TIMESTAMP` would be the obvious SQLite spelling and is useless
    here: it resolves to the second, so rows written together tie and "newest"
    becomes arbitrary. `%f` gives milliseconds, and the trailing zeroes pad it
    to the six digits the result parser reads as microseconds.
    """

    type = DateTime(timezone=True)
    inherit_cache = True


@compiles(wall_clock)
def _wall_clock(element, compiler, **kw) -> str:
    return "strftime('%Y-%m-%d %H:%M:%f000', 'now')"


@compiles(wall_clock, "postgresql")
def _wall_clock_pg(element, compiler, **kw) -> str:
    return "clock_timestamp()"


class Base(DeclarativeBase):
    pass


def _pk() -> Mapped[UUID]:
    return mapped_column(primary_key=True, default=uuid4)


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class DocType(Base):
    __tablename__ = "doc_type"

    id: Mapped[UUID] = _pk()
    key: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    created_at: Mapped[datetime] = _created()

    versions: Mapped[list["DocTypeVersion"]] = relationship(
        back_populates="doc_type", cascade="all, delete-orphan", order_by="DocTypeVersion.version"
    )


class DocTypeVersion(Base):
    """An immutable published spec. Documents pin one (DESIGN decision 1)."""

    __tablename__ = "doc_type_version"
    __table_args__ = (UniqueConstraint("doc_type_id", "version"),)

    id: Mapped[UUID] = _pk()
    doc_type_id: Mapped[UUID] = mapped_column(ForeignKey("doc_type.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    spec: Mapped[dict] = mapped_column(Json, nullable=False)
    published_at: Mapped[datetime] = _created()

    # The docx template, bound to this version and carried forward when the next
    # one is published. The *spec* is what immutability protects: documents pin a
    # version so the rules cannot move under them. Branding is the opposite case —
    # DESIGN §4 wants an approved document re-renderable under a new logo without
    # touching content — so the template is an attachment that may be replaced,
    # and the lint that guards it runs against this version's frozen spec.
    template_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    template_filename: Mapped[str | None] = mapped_column(String(300), nullable=True)

    doc_type: Mapped[DocType] = relationship(back_populates="versions")


class DocTypeDraft(Base):
    """A document type being built, before it is a version.

    `spec` is raw JSON, not a validated spec, and that is the point. A structured
    editor is a sequence of small edits and the states in between are legitimately
    broken — a section exists before its blocks do, a check before the column it
    checks. Storing a `DocTypeSpec` here would make the editor unable to save the
    very states it exists to pass through (ARCHITECTURE §15.2).

    Server-held rather than client-held for the same reason as everything else:
    the server stays the only authority, and a closed tab costs nothing.
    `updated_at` doubles as the optimistic-concurrency token — an edit submits the
    value it was rendered from, and a stale one is refused rather than allowed to
    overwrite work in silence.
    """

    __tablename__ = "doc_type_draft"

    id: Mapped[UUID] = _pk()
    # Null while the type is new: it has no published versions to belong to yet.
    doc_type_key: Mapped[str | None] = mapped_column(String(100), index=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    spec: Mapped[dict] = mapped_column(Json, nullable=False)
    # What the assistant suggested and nobody has kept or discarded yet, by slot
    # ("questions:<section>", "criterion:<section>"). Beside the spec, never in
    # it: a suggestion is not part of the type. Written without moving
    # `updated_at`, because a suggestion is not an edit and must not make every
    # open form stale.
    suggestions: Mapped[dict | None] = mapped_column(Json)
    based_on: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Document(Base):
    __tablename__ = "document"

    id: Mapped[UUID] = _pk()
    doc_type_version_id: Mapped[UUID] = mapped_column(ForeignKey("doc_type_version.id"), index=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="draft")
    created_at: Mapped[datetime] = _created()

    version: Mapped[DocTypeVersion] = relationship(lazy="joined")
    sections: Mapped[list["Section"]] = relationship(
        back_populates="document", cascade="all, delete-orphan"
    )


class Section(Base):
    """Status is derived, not stored — see engine/state.py.

    What is stored is the two facts a computation cannot recover: whether a human
    marked it complete, and whether an upstream change has been flagged as
    affecting it.
    """

    __tablename__ = "section"
    __table_args__ = (UniqueConstraint("document_id", "key"),)

    id: Mapped[UUID] = _pk()
    document_id: Mapped[UUID] = mapped_column(ForeignKey("document.id", ondelete="CASCADE"))
    key: Mapped[str] = mapped_column(String(100), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stale: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    document: Mapped[Document] = relationship(back_populates="sections")
    blocks: Mapped[list["Block"]] = relationship(
        back_populates="section", cascade="all, delete-orphan"
    )
    answers: Mapped[list["Answer"]] = relationship(
        back_populates="section", cascade="all, delete-orphan"
    )


class EvidenceItem(Base):
    """What the author supplied, kept exactly as they supplied it.

    The pasted blob is the document's raw material and the record of what a
    person actually said. Nothing rewrites it — mapping, prefilling and drafting
    all point into it instead (DESIGN §6.1, §7). `kind` is `text` today; image
    evidence lands in the same pool, which is what `image_ref` blocks will
    reference.
    """

    __tablename__ = "evidence_item"

    id: Mapped[UUID] = _pk()
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("document.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="text")
    text: Mapped[str | None] = mapped_column(Text)
    uri: Mapped[str | None] = mapped_column(Text)
    caption: Mapped[str | None] = mapped_column(Text)
    meta: Mapped[dict | None] = mapped_column(Json)
    created_at: Mapped[datetime] = _created()

    links: Mapped[list["EvidenceLink"]] = relationship(
        back_populates="item", cascade="all, delete-orphan"
    )


class EvidenceLink(Base):
    """A claim that one part of an evidence item belongs to one section.

    `quote` is verbatim from the item and is verified against it before the row
    exists, so a link can only ever carry the author's own words. That is what
    makes intake safe to run automatically: the worst a bad mapping can do is file
    a real sentence under the wrong heading, where a person will see it.
    """

    __tablename__ = "evidence_link"

    id: Mapped[UUID] = _pk()
    evidence_id: Mapped[UUID] = mapped_column(
        ForeignKey("evidence_item.id", ondelete="CASCADE"), index=True
    )
    section_key: Mapped[str] = mapped_column(String(100), nullable=False)
    quote: Mapped[str] = mapped_column(Text, nullable=False)
    why: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = _created()

    item: Mapped[EvidenceItem] = relationship(back_populates="links")


class Answer(Base):
    """A creator's answer to a spec question. Input to drafting, never content
    directly (DESIGN decision 13).

    `source` is `user` for an answer a person gave or confirmed, and `proposed`
    for one intake derived from their pasted material. A proposed answer fills the
    field in but does not count as answered: drafting stays locked until a person
    has looked at it and saved, which is the confirmation step DESIGN §6.2 asks
    for.
    """

    __tablename__ = "answer"
    __table_args__ = (UniqueConstraint("section_id", "question_key"),)

    id: Mapped[UUID] = _pk()
    section_id: Mapped[UUID] = mapped_column(ForeignKey("section.id", ondelete="CASCADE"))
    question_key: Mapped[str] = mapped_column(String(100), nullable=False)
    value: Mapped[dict] = mapped_column(Json, nullable=False)  # {"v": ...}
    source: Mapped[str] = mapped_column(String(30), nullable=False, default="user")
    created_at: Mapped[datetime] = _created()

    section: Mapped[Section] = relationship(back_populates="answers")


class Block(Base):
    __tablename__ = "block"
    __table_args__ = (UniqueConstraint("section_id", "key"),)

    id: Mapped[UUID] = _pk()
    section_id: Mapped[UUID] = mapped_column(ForeignKey("section.id", ondelete="CASCADE"))
    key: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)

    section: Mapped[Section] = relationship(back_populates="blocks")
    revisions: Mapped[list["Revision"]] = relationship(
        back_populates="block", cascade="all, delete-orphan", order_by="Revision.seq"
    )
    proposals: Mapped[list["Proposal"]] = relationship(
        back_populates="block", cascade="all, delete-orphan"
    )
    pins: Mapped[list["BlockPin"]] = relationship(
        back_populates="block", cascade="all, delete-orphan", order_by="BlockPin.created_at"
    )
    messages: Mapped[list["BlockMessage"]] = relationship(
        back_populates="block", cascade="all, delete-orphan", order_by="BlockMessage.created_at"
    )


class BlockPin(Base):
    """A passage of a block the author has settled, and a rewrite may not move.

    Stored as the text itself rather than as offsets, because a pin outlives the
    text it was taken from: it is pinned, so a rewrite that satisfies it still
    contains it, and the offsets it had before are void either way. Resolving a
    pin is therefore a search of whatever text is in front of the author — the
    block's content, or the draft the assistant last proposed.
    """

    __tablename__ = "block_pin"

    id: Mapped[UUID] = _pk()
    block_id: Mapped[UUID] = mapped_column(ForeignKey("block.id", ondelete="CASCADE"), index=True)
    quote: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = _created()

    block: Mapped[Block] = relationship(back_populates="pins")


class BlockMessage(Base):
    """One message of the open discussion about a block.

    Separate from `Proposal` because nothing here can be accepted: the assistant's
    side is advice to the author, never a value for the block (DESIGN invariant I
    holds by construction). `status` is `writing` while a reply streams in.
    """

    __tablename__ = "block_message"

    id: Mapped[UUID] = _pk()
    block_id: Mapped[UUID] = mapped_column(ForeignKey("block.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(20), nullable=False)  # author | assistant
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="done")
    created_at: Mapped[datetime] = _created()

    block: Mapped[Block] = relationship(back_populates="messages")


class Revision(Base):
    """Append-only. The latest revision of a block IS the block's content."""

    __tablename__ = "revision"
    __table_args__ = (UniqueConstraint("block_id", "seq"),)

    id: Mapped[UUID] = _pk()
    block_id: Mapped[UUID] = mapped_column(ForeignKey("block.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    value: Mapped[dict] = mapped_column(Json, nullable=False)  # {"v": ...}
    author: Mapped[str] = mapped_column(String(40), nullable=False)  # user|llm_accepted|...
    actor: Mapped[str] = mapped_column(String(100), nullable=False, default="local")
    proposal_id: Mapped[UUID | None] = mapped_column(ForeignKey("proposal.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _created()

    block: Mapped[Block] = relationship(back_populates="revisions")


class Proposal(Base):
    """Model output. Becomes content only when a human accepts it, and survives
    its outcome either way — the rows behind the decision log (DESIGN §14.1).

    A row is also one turn of the conversation about a block: `remark` is what the
    author asked for, and it is written before the call is made, so an instruction
    is never lost to a model that was unreachable. A turn the author started but
    the assistant has not answered yet is `requested` and carries no value.
    """

    __tablename__ = "proposal"

    id: Mapped[UUID] = _pk()
    block_id: Mapped[UUID] = mapped_column(ForeignKey("block.id", ondelete="CASCADE"), index=True)
    anchor: Mapped[dict | None] = mapped_column(Json)  # null = whole block
    proposed_value: Mapped[dict] = mapped_column(Json, nullable=False)
    remark: Mapped[str | None] = mapped_column(Text)  # null = nobody asked; this is a first draft
    rationale: Mapped[str | None] = mapped_column(Text)
    based_on: Mapped[list | None] = mapped_column(Json)
    confidence: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")
    created_at: Mapped[datetime] = _created()
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[str | None] = mapped_column(String(100))

    block: Mapped[Block] = relationship(back_populates="proposals")


class Job(Base):
    """Slow work, tracked in a row.

    LLM work is slow enough to need progress and cancellation, not slow enough to
    need a broker. v1 runs the worker in-process; because the state lives here and
    not in memory, moving it to its own process later is a deployment change
    rather than a rewrite.
    """

    __tablename__ = "job"
    __table_args__ = (
        Index("ix_job_document_created", "document_id", "created_at"),
        Index("ix_job_status_scope", "status", "scope"),
    )

    id: Mapped[UUID] = _pk()
    document_id: Mapped[UUID | None] = mapped_column(ForeignKey("document.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(50), nullable=False)
    scope: Mapped[str | None] = mapped_column(String(100))  # e.g. the section key
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    step: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    message: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict | None] = mapped_column(Json)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def done(self) -> bool:
        return self.status in ("succeeded", "failed")

    @property
    def percent(self) -> int:
        return int(100 * self.step / self.total) if self.total else 0


class Export(Base):
    """A document that left the building.

    `override_reason` is the record of someone exporting past a failing gate.
    People will need to do that — a report goes out on a deadline with a check
    still red — and the useful thing is to record the decision rather than
    pretend it will not happen (DESIGN §7).
    """

    __tablename__ = "export"

    id: Mapped[UUID] = _pk()
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("document.id", ondelete="CASCADE"), index=True
    )
    format: Mapped[str] = mapped_column(String(20), nullable=False)
    uri: Mapped[str | None] = mapped_column(Text)
    filename: Mapped[str] = mapped_column(String(300), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gate_passed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    blockers: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Recorded separately because "shipped past 9 known problems" and "shipped
    # without running the checks" are different admissions, and the record should
    # say which one this was.
    unchecked: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    override_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()


class Assessment(Base):
    __tablename__ = "assessment"

    id: Mapped[UUID] = _pk()
    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("document.id", ondelete="CASCADE"), index=True
    )
    scope: Mapped[str] = mapped_column(String(100), nullable=False, default="document")
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = _created()

    results: Mapped[list["CheckResult"]] = relationship(
        back_populates="assessment", cascade="all, delete-orphan"
    )


class CheckResult(Base):
    """Kept, never overwritten. Each run appends — the history is the audit trail."""

    __tablename__ = "check_result"

    id: Mapped[UUID] = _pk()
    assessment_id: Mapped[UUID] = mapped_column(
        ForeignKey("assessment.id", ondelete="CASCADE"), index=True
    )
    check_id: Mapped[str] = mapped_column(String(100), nullable=False)
    section_key: Mapped[str | None] = mapped_column(String(100))
    # deterministic | judged. Recorded rather than inferred: deterministic results
    # are recomputed live on every view, so only the judged ones are read back,
    # and guessing which is which from another column would eventually be wrong.
    species: Mapped[str] = mapped_column(String(20), nullable=False, default="deterministic")
    result: Mapped[str] = mapped_column(String(20), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    evidence: Mapped[list | None] = mapped_column(Json)
    confidence: Mapped[float | None] = mapped_column(Float)

    assessment: Mapped[Assessment] = relationship(back_populates="results")


class Event(Base):
    """What happened, for an administrator watching the installation.

    Not a debug log and not an audit trail of content — revisions already are
    that. This is operational: which model calls were made, how long they took,
    which background work succeeded, and what came out the other end.

    Deliberately not joined to anything. A document deleted later should not
    take the record of the work done on it with it, so `document_id` is a plain
    column with no foreign key, and the summary carries enough to read the row
    on its own.
    """

    __tablename__ = "event"

    id: Mapped[UUID] = _pk()
    at: Mapped[datetime] = _created()
    # assistant | job | document | type — what the row is about, for filtering.
    category: Mapped[str] = mapped_column(String(20), nullable=False)
    # A dotted name: llm.call, job.finished, export.made. Specific enough to
    # count, stable enough to filter on.
    kind: Mapped[str] = mapped_column(String(50), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    document_id: Mapped[UUID | None] = mapped_column()
    # Numbers worth showing beside the row: duration_ms, tokens, per_second.
    # A column apiece would be mostly nulls, since each kind measures its own.
    meta: Mapped[dict | None] = mapped_column(Json)


class LLMExchange(Base):
    """What one model call was asked and what it answered.

    Kept apart from `Event` rather than as two more columns on it, because the
    two are read in completely different ways: the log is scanned sixty rows at a
    time and must stay cheap, while an exchange is opened one at a time and is
    kilobytes of the author's material. A query for the log never touches this
    table.

    The foreign key is the exception to `Event` having none, and it is deliberate
    in the same way their absence is: an exchange is meaningless without the row
    it explains, so `CASCADE` makes rotating the log rotate the payloads with it
    and there is no second retention rule to keep in step.
    """

    __tablename__ = "llm_exchange"

    id: Mapped[UUID] = _pk()
    event_id: Mapped[UUID] = mapped_column(
        ForeignKey("event.id", ondelete="CASCADE"), index=True, unique=True
    )
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    response: Mapped[str] = mapped_column(Text, nullable=False)


class EvidenceCase(Base):
    """One pile of material about one problem.

    The evidence desk's root. Deliberately not related to `document`: a case may
    feed several documents, or none, and the desk is useful before anything is
    written. The bridge between the two is an export a person reads
    (EVIDENCE-DESK §11), so there is no foreign key to add here until that is
    built deliberately.
    """

    __tablename__ = "evidence_case"

    id: Mapped[UUID] = _pk()
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    # The question set this case was seeded from, by key rather than by id: a set
    # is mutable and may be deleted, and losing the record of which one a case
    # started from would be worse than the key going stale.
    from_set: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    sources: Mapped[list["EvidenceSource"]] = relationship(
        back_populates="case", cascade="all, delete-orphan"
    )
    questions: Mapped[list["EvidenceQuestion"]] = relationship(
        back_populates="case", cascade="all, delete-orphan", order_by="EvidenceQuestion.seq"
    )


class EvidenceSource(Base):
    """One file, one paste, or one image dropped on the desk.

    `text` is what the parser read, kept verbatim, because every chunk's offsets
    index into it and because *show me what you actually read* is the one
    debugging surface a parser needs.

    The mail columns are columns rather than keys in `meta` on purpose: who sent
    a passage changes what the passage is worth — the same sentence means one
    thing from the customer's domain and the opposite from a colleague — so it
    has to be filterable and displayable, not merely stored (EVIDENCE-DESK §4.3).
    """

    __tablename__ = "evidence_source"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    case_id: Mapped[UUID] = mapped_column(
        ForeignKey("evidence_case.id", ondelete="CASCADE"), index=True
    )
    # An attachment's parent mail. SET NULL rather than CASCADE: removing the
    # mail should not silently take the measurement report that came with it.
    parent_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("evidence_source.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="file")
    filename: Mapped[str] = mapped_column(String(400), nullable=False, default="")
    media_type: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # The digest of the bytes that arrived, which is how a file already in this
    # case is recognised. Deliberately not unique: the repeat is kept as a row so
    # the pile shows what was dropped, and `status` is what says it is one.
    sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    uri: Mapped[str | None] = mapped_column(Text)
    # queued | parsed | failed | repeat. A `repeat` is a source whose bytes are
    # already in this case: listed, never parsed, and taking no further part.
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    error: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str | None] = mapped_column(Text)
    pages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    parser: Mapped[str | None] = mapped_column(String(30))
    language: Mapped[str | None] = mapped_column(String(10))
    language_confidence: Mapped[float | None] = mapped_column(Float)
    # True once a person has corrected the detection, so a re-parse does not
    # overwrite their answer with the detector's.
    language_set: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sender: Mapped[str | None] = mapped_column(String(320))
    sender_name: Mapped[str | None] = mapped_column(String(300))
    sender_domain: Mapped[str | None] = mapped_column(String(300), index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    subject: Mapped[str | None] = mapped_column(Text)
    meta: Mapped[dict | None] = mapped_column(Json)
    created_at: Mapped[datetime] = _created()

    case: Mapped[EvidenceCase] = relationship(back_populates="sources")
    chunks: Mapped[list["EvidenceChunk"]] = relationship(
        back_populates="source", cascade="all, delete-orphan", order_by="EvidenceChunk.seq"
    )

    @property
    def label(self) -> str:
        """What to call this where it is listed.

        An `.eml` filename is usually meaningless — `RE RE FW 2026-03.eml` — and
        the subject is what a person recognises it by.
        """
        return (self.subject or "").strip() or self.filename or "pasted text"

    @property
    def counts(self) -> bool:
        """Does this source take part in anything beyond being listed?

        False for a repeat: it is kept so the pile shows what was dropped, and is
        otherwise invisible — not parsed, no passages, no images, nothing to
        search.
        """
        return self.status != "repeat"


class EvidenceChunk(Base):
    """An ordered, provenance-carrying slice of one source.

    `char_from`/`char_to` index into `EvidenceSource.text`, and
    `text == source.text[char_from:char_to]` holds exactly. That is what keeps a
    quotation verifiable once the source no longer fits in one prompt, which is
    the whole reason chunks exist rather than one blob per file.
    """

    __tablename__ = "evidence_chunk"
    __table_args__ = (UniqueConstraint("source_id", "seq"),)

    id: Mapped[UUID] = _pk()
    source_id: Mapped[UUID] = mapped_column(
        ForeignKey("evidence_source.id", ondelete="CASCADE"), index=True
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    char_from: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    char_to: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    page_from: Mapped[int | None] = mapped_column(Integer)
    page_to: Mapped[int | None] = mapped_column(Integer)
    # The heading trail above this chunk, joined for reading: "3. Messergebnisse › Tabelle 2".
    path: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="text")
    # What the unit knew about itself — for a mail thread, the sender and date of
    # the reply this came from.
    meta: Mapped[dict | None] = mapped_column(Json)

    source: Mapped[EvidenceSource] = relationship(back_populates="chunks")


class EvidenceAsset(Base):
    """An image found in a source, or dropped on the desk directly.

    `sha256` is the deduplication key and is unique per case: a letterhead on
    twenty pages of one PDF, and the same letterhead in the next file, are one
    asset. Enforced in the database rather than only in the harvester, because
    two files parsing concurrently would otherwise both insert it.
    """

    # Filled by `evidence.assets_of` from the source row, for the card. Not
    # columns: they are derived, and a template reading them through the
    # relationship would lazy-load after the session has gone.
    source_kind: str = ""
    source_name: str = ""

    @property
    def image_kind(self) -> str:
        """What this image *is*, which is not what it came out of.

        The pill on an image card says JPG or PNG. Labelling the thumbnail of a
        photograph `DOCX` describes the envelope rather than the thing, and the
        envelope already has its own line underneath.
        """
        subtype = (self.media_type or "").rpartition("/")[2].lower()
        return {"jpeg": "jpg", "svg+xml": "svg", "tiff": "tif"}.get(subtype, subtype) or "img"

    __tablename__ = "evidence_asset"
    __table_args__ = (UniqueConstraint("case_id", "sha256"),)

    id: Mapped[UUID] = _pk()
    case_id: Mapped[UUID] = mapped_column(
        ForeignKey("evidence_case.id", ondelete="CASCADE"), index=True
    )
    source_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("evidence_source.id", ondelete="SET NULL")
    )
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    uri: Mapped[str] = mapped_column(Text, nullable=False)
    thumb_uri: Mapped[str | None] = mapped_column(Text)
    media_type: Mapped[str] = mapped_column(String(120), nullable=False, default="image/png")
    width: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    height: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    page: Mapped[int | None] = mapped_column(Integer)
    # What the assistant said it shows. Empty where no multimodal endpoint is
    # configured, which is a degraded tray rather than a broken one.
    caption: Mapped[str | None] = mapped_column(Text)
    # What a person typed about it, which always wins over the caption.
    label: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    created_at: Mapped[datetime] = _created()
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class QuestionSet(Base):
    """A saved list of questions and their commands, for a recurring kind of case.

    `questions` is one JSONB document validated by Pydantic on read — the same
    choice as `doc_type_version.spec`, and for the same reason: it is authored,
    saved and reused as a unit, and shredding it across tables would buy query
    flexibility nobody wants.

    Unlike a doc type version it is **mutable and unversioned**, which is the one
    place the desk deliberately differs. A version is immutable because documents
    pin it and a rule must not move under work in progress. Nothing pins a set:
    loading one copies its questions into a case, and from that moment the case
    owns them. A set is a convenience, not a contract.
    """

    __tablename__ = "question_set"

    id: Mapped[UUID] = _pk()
    key: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    questions: Mapped[list] = mapped_column(Json, nullable=False, default=list)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class EvidenceQuestion(Base):
    """Something that has to come out of the pile, and how to find it.

    A row rather than part of a JSONB document — the opposite choice from
    `QuestionSet` and for the reason already on record in this schema: these are
    edited individually, one at a time, and each is referenced by its candidates.
    """

    __tablename__ = "evidence_question"
    __table_args__ = (UniqueConstraint("case_id", "key"),)

    id: Mapped[UUID] = _pk()
    case_id: Mapped[UUID] = mapped_column(
        ForeignKey("evidence_case.id", ondelete="CASCADE"), index=True
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    key: Mapped[str] = mapped_column(String(100), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    # The spec model's QuestionType, plus `identifier`. Shared vocabulary so the
    # seam to doc-type questions is a mapping rather than a translation.
    type: Mapped[str] = mapped_column(String(20), nullable=False, default="text")
    options: Mapped[list | None] = mapped_column(Json)
    # Whether several values are an answer or a contradiction. "Which part
    # number?" has one; "which batches?" has four, and the review surface has to
    # let a person take all of them.
    multiple: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    commands: Mapped[list] = mapped_column(Json, nullable=False, default=list)
    created_at: Mapped[datetime] = _created()

    case: Mapped[EvidenceCase] = relationship(back_populates="questions")
    candidates: Mapped[list["EvidenceCandidate"]] = relationship(
        back_populates="question", cascade="all, delete-orphan"
    )


class EvidenceRun(Base):
    """One pass over the pile, and what each stage of it did.

    A row rather than a side effect, for the reason `llm_call` is a row: six
    candidates out of 48 chunks is either a precise instrument or a broken one,
    and the difference is invisible unless the run says which. `stats` carries
    the funnel — scanned, hit, asked, found, and everything dropped with its
    reason — and the test suite asserts those numbers reconcile.

    Runs are kept, so two runs either side of an authoring change can be
    compared. "13 calls → 4 calls, same five findings" is the sentence that
    justifies the formulate step.
    """

    __tablename__ = "evidence_run"

    id: Mapped[UUID] = _pk()
    case_id: Mapped[UUID] = mapped_column(
        ForeignKey("evidence_case.id", ondelete="CASCADE"), index=True
    )
    sources: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stats: Mapped[dict | None] = mapped_column(Json)
    errors: Mapped[list | None] = mapped_column(Json)
    created_at: Mapped[datetime] = _created()


class EvidenceCandidate(Base):
    """One proposed answer to one question, with the passage behind it.

    Candidates are their own rows and **survive their outcome**, exactly as
    `Proposal` does: what the material offered is the audit trail, whether or not
    anybody took it. `status` moves `pending → accepted | dismissed` and nothing
    is deleted.

    That is also what makes a second run additive rather than annoying. The
    unique constraint on `(question_id, value_norm)` is what guarantees it: an
    accepted value stays a finding, a dismissed one is never offered again, and
    only pending rows are replaced.
    """

    __tablename__ = "evidence_candidate"
    __table_args__ = (UniqueConstraint("question_id", "value_norm"),)

    id: Mapped[UUID] = _pk()
    question_id: Mapped[UUID] = mapped_column(
        ForeignKey("evidence_question.id", ondelete="CASCADE"), index=True
    )
    run_id: Mapped[UUID | None] = mapped_column(ForeignKey("evidence_run.id", ondelete="SET NULL"))
    value: Mapped[str] = mapped_column(Text, nullable=False)
    # The dedupe key, stored rather than recomputed because it is what the
    # unique constraint is on.
    value_norm: Mapped[str] = mapped_column(Text, nullable=False)
    quote: Mapped[str | None] = mapped_column(Text)
    source_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("evidence_source.id", ondelete="SET NULL")
    )
    chunk_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("evidence_chunk.id", ondelete="SET NULL")
    )
    char_from: Mapped[int | None] = mapped_column(Integer)
    char_to: Mapped[int | None] = mapped_column(Integer)
    # pattern | keyword_ask | ask — which tier found it, and therefore what its
    # score means. Never compared across tiers (EVIDENCE-DESK §6.6).
    tier: Mapped[str] = mapped_column(String(20), nullable=False, default="pattern")
    score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    # Where ranking was involved: "chunk ranked 2 of 48".
    rank: Mapped[int | None] = mapped_column(Integer)
    ranked_of: Mapped[int | None] = mapped_column(Integer)
    # How this was found, in one line a person can read, plus every other place
    # the same value turned up. JSONB rather than a table of its own: an
    # occurrence is only ever read beside the candidate it belongs to, so a row
    # apiece would be a join to render a bullet list.
    found_by: Mapped[str | None] = mapped_column(Text)
    occurrences: Mapped[list | None] = mapped_column(Json)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    created_at: Mapped[datetime] = _created()
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    question: Mapped[EvidenceQuestion] = relationship(back_populates="candidates")

    @property
    def places(self) -> int:
        return max(len(self.occurrences or []), 1)


class HouseStyle(Base):
    """The company .docx every export falls back to, installation-wide.

    One row per upload, newest in force. History exists only so the previous
    couple can be downloaded and compared — not for reproducibility, which is
    already covered: exports are kept as bytes, so an old deliverable is
    retrievable without reassembling what produced it.

    Unlike a document type's template this is not bound to anything, which is the
    whole point. It brands every type that has no template of its own, so
    replacing it changes every future export of those types.
    """

    __tablename__ = "house_style"

    id: Mapped[UUID] = _pk()
    uri: Mapped[str] = mapped_column(Text, nullable=False)
    filename: Mapped[str] = mapped_column(String(300), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # `clock_timestamp()`, not the `now()` every other table uses: here the
    # timestamp is the ordering key that decides which upload is in force, and
    # `now()` is the *transaction* time, so two rows written in one transaction
    # tie and "newest" becomes whatever order the index felt like.
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=wall_clock(), nullable=False
    )


class AppSetting(Base):
    """Installation-wide settings saved from the admin UI (e.g. auth/directory).

    Non-secret structured settings live here and overlay environment defaults so
    an administrator can configure LDAPS or OIDC in the browser after first
    login without editing files by hand. Secrets stay in `.env` (chmod 0600) or
    process environment variables and are never stored in this table.
    """

    __tablename__ = "app_setting"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict] = mapped_column(Json, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AppUser(Base):
    """A person who can sign in: local, LDAPS (Active Directory), or OIDC.

    Directory and OIDC rows are created on first login and refreshed on every
    subsequent login from the directory's groups, so a role change in AD or the
    identity provider takes effect on the next sign-in. Local accounts carry an
    scrypt password hash and exist for the first-login bootstrap admin and for
    deployments that do not connect an external directory.
    """

    __tablename__ = "app_user"
    __table_args__ = (UniqueConstraint("source", "username"),)

    id: Mapped[UUID] = _pk()
    # local | ldap | oidc
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    username: Mapped[str] = mapped_column(String(120), nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_rule_builder: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Lowercased group DNs / names from the last login (or set on a local user).
    groups: Mapped[list] = mapped_column(Json, nullable=False, default=list)
    disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = _created()
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    sessions: Mapped[list["UserSession"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class UserSession(Base):
    """An active login session. Only the SHA-256 of the cookie token is stored."""

    __tablename__ = "user_session"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("app_user.id", ondelete="CASCADE"), index=True, nullable=False
    )
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, nullable=False
    )

    user: Mapped[AppUser] = relationship(back_populates="sessions")


class OidcLogin(Base):
    """A pending OIDC authorization code + PKCE exchange (short-lived, 10 min).

    For a test login started by an admin (`test_by` set), `settings` holds the
    unsaved non-secret configuration being tested and `result` holds the
    step-by-step outcome so the callback never replaces the admin's session.
    """

    __tablename__ = "oidc_login"

    state: Mapped[str] = mapped_column(String(128), primary_key=True)
    nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    verifier: Mapped[str] = mapped_column(String(256), nullable=False)
    test_by: Mapped[UUID | None] = mapped_column(
        ForeignKey("app_user.id", ondelete="CASCADE"), nullable=True
    )
    settings: Mapped[dict | None] = mapped_column(Json, nullable=True)
    result: Mapped[list | None] = mapped_column(Json, nullable=True)
    created_at: Mapped[datetime] = _created()
