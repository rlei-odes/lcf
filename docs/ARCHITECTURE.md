# Lancy Content Flow — Architecture

> Status: **draft v0.2** · 2026-09-20 · companions: [DESIGN.md](DESIGN.md) ·
> [BACKLOG.md](BACKLOG.md)
>
> This document describes what is built. What is not is in the backlog.

## 1. Shape: one service

```
┌────────────────────────────────────────────────────────────┐
│  lcf   (single Python service)                             │
│                                                            │
│   FastAPI                                                  │
│    ├── Jinja2 templates + HTMX        ← the UI             │
│    │     └── JS islands: editor, suggestion overlay        │
│    ├── HTTP routes (thin)                                  │
│    └── service layer  ← the real contract                  │
│          spec · engine · llm · evidence · render · jobs    │
└───────────┬──────────────┬──────────────┬──────────────────┘
            │              │              │
   OpenAI-compatible  SQLAlchemy   S3 (boto3)
            │              │              │
            ▼              ▼              ▼
   ┌────────────────┐  ┌──────────────────────────┐
   │  LLM host      │  │  data host               │
   │                │  │                          │
   │  vLLM          │  │  PostgreSQL   versitygw  │
   │  multimodal    │  │  or Turso     (S3 API)   │
   │  (image budget │  │                          │
   │   per call)    │  │                          │
   └────────────────┘  └──────────────────────────┘
```

Everything runs on the local network. No cloud dependency, no egress.

### Why not a split frontend and backend

The guided flow is **server-held state**: which section you're on, what's answered, what's
proposed, what's stale. A SPA would mirror that state in the browser and the two would drift —
and every flow rule would end up expressed twice. HTMX suits this exactly: accepting a proposal is
a `POST` that swaps in new HTML, and the server stays the only authority on what the document is.

JS is used where it genuinely earns its place, and nowhere else — the markdown editor and its
suggestion overlay (§6).

### The service layer is the contract, not HTTP

Capabilities are **plain Python functions** — typed, transactional, fully testable without a web
server. HTTP routes are a thin skin over them; so is anything else we add later.

This deliberately replaces v0.1's "everything must be an API call" rule, which conflated two
claims. *A document can be produced by one API call* was never true — the flow is stateful and
iterative by nature, and pretending otherwise would have distorted the design. *Every capability is
reachable programmatically* is worth keeping, and a service layer gives it to us more cheaply than
an HTTP-first mandate did.

## 2. Stack

| Concern | Choice | Notes |
|---|---|---|
| Language | Python 3.13 | |
| Web | FastAPI + uvicorn | Routes, templates and JSON from one app |
| Templates | Jinja2 | Server-rendered HTML is the UI |
| Interactivity | HTMX 2 | Swaps; no build step needed. Vendored, not from a CDN |
| Editor island | TipTap (ProseMirror), vanilla | Bundled with esbuild — the only JS build |
| CSS | Tailwind CLI (standalone binary) | No Node project required |
| Validation | Pydantic v2 | Also the source of every LLM output schema |
| Settings | pydantic-settings | `.env` driven |
| ORM | SQLAlchemy 2 (async) + asyncpg or pyturso | |
| Migrations | Alembic | From commit 1 |
| LLM client | `openai` SDK → vLLM | OpenAI-compatible, guided decoding |
| Markdown | markdown-it-py | Parse, restrict, normalise (DESIGN §9) |
| docx | docform + python-docx | Jinja tags in a real Word template |
| Object storage | boto3 → versitygw | |
| Logging | loguru | |
| Lint / test | ruff, pytest | |

Full library shortlist with rationale: [§12](#12-library-shortlist).

### Deliberately absent

| Not using | Instead | Why |
|---|---|---|
| A JS framework | Server-rendered HTML + islands | The state lives on the server; mirroring it is the cost, not the feature |
| Redis / Celery | Postgres job table | One less service; we need job rows for progress and audit anyway |
| A vector DB | Context + rolling summaries | Retrieval is a different product |
| A workflow engine | State machine over `depends_on` | The graph is small and the semantics are ours |
| A rules DSL | Closed vocabulary of check kinds | A DSL is a language to learn, document and debug |
| A git library | YAML export/import | Version control specs yourself; no credentials, no merge UI |

## 3. Repository layout

```
lcf/
├── src/lcf/
│   ├── cli.py              # serve, buckets, walkthrough
│   ├── core/               # config, db session, logging
│   ├── models/             # SQLAlchemy
│   ├── services/           # THE CONTRACT — plain functions, no HTTP
│   │   ├── doc_types.py    #   publish, validate, import/export
│   │   ├── documents.py    #   create, section state, blocks
│   │   ├── proposals.py    #   propose, accept, reject, revise
│   │   ├── assessment.py   #   run checks, gate, report
│   │   ├── intake.py       #   evidence: paste, map, prefill
│   │   ├── evidence.py     #   the desk: cases, sources, questions, sets
│   │   ├── extraction.py   #   the desk: plan, run, candidates, findings
│   │   ├── exports.py      #   render, gate, store, record
│   │   ├── templates.py    #   docx template: starter, lint, attach
│   │   ├── drafts.py       #   the structured spec editor's draft
│   │   └── jobs.py         #   queue, worker, progress
│   ├── spec/               # spec model, YAML round-trip, linter, describe
│   ├── engine/             # state machine, staleness, composition
│   │   └── checks/         #   deterministic.py  judged.py
│   ├── ingest/             # parse, chunk, detect language, rank, normalise
│   ├── llm/                # provider, typed calls, schemas, quoting
│   ├── render/             # neutral (json), markdown, docx + template linter
│   ├── storage/            # S3 and the local disk
│   └── web/                # routes, templates/, static/
├── alembic/
├── tests/
├── docs/
│   ├── DESIGN.md · ARCHITECTURE.md · BACKLOG.md · EVIDENCE-DESK.md
│   └── examples/*.yaml
└── .env.example
```

`spec/`, `engine/`, `ingest/` and `render/` **know nothing of each other beyond data**. `engine/`
never imports `render/`; `render/` never imports `engine/`; none of them imports a database, a
storage backend or a service. That boundary is the code-level expression of
[DESIGN §4](DESIGN.md#4-three-artifacts-kept-apart), and `tests/test_boundaries.py` asserts it per
package rather than leaving it to be remembered.

`ingest/` is the newest of the four and the rule earns the most there: a parser, a chunker and a
ranker that take a bytestring and return dataclasses are testable without a database, a web server
or a model, which is where almost everything that can go wrong in them lives.

## 4. Data model

```
doc_type ──┬─< doc_type_version ─┐         (spec immutable, pinned by document;
           │                    │          carries the docx template)
           │                    │
           └─< exemplar         │         section_key, block_key, value,
                                │         harvested_from (revision id)
document ───────────────────────┘
   ├──< evidence_item        kind, uri, text, caption, meta      (verbatim, never edited)
   │      └──< evidence_link      section_key, quote, why, confidence
   ├──< section              key, status
   │      ├──< answer        question_key, value, source
   │      └──< block         key, kind
   │             ├──< revision    seq, value, author, proposal_id     (append-only)
   │             ├──< block_pin   quote — a passage a rewrite may not move
   │             ├──< block_message  role, content, status — the open discussion
   │             └──< proposal    anchor, proposed_value, remark, rationale,
   │                              based_on, confidence, status
   ├──< assessment ──< check_result
   ├──< job
   └──< export               format, uri

event ──< llm_exchange     the log, and what one model call was asked and
   kind, ok, summary,      answered. `event` has no foreign key to anything
   meta, document_id       by design; the exchange's is the one exception,
                           and cascades, so rotating the log rotates payloads

                                           (the evidence desk — its own root,
                                            deliberately not joined to document)
evidence_case ──┬──< evidence_source ──< evidence_chunk
                │      file|paste; parsed      seq, pages, heading trail,
                │      text, language,         offsets into source.text, meta
                │      sender, sender_domain
                ├──< evidence_asset       image: uri, thumb, sha256, caption
                ├──< evidence_run         per-stage counts — the funnel
                └──< evidence_question ──< evidence_candidate
                       key, prompt, type,       value, value_norm, quote, tier,
                       multiple, commands       score, provenance, status

question_set         key, title, questions JSONB   (unpinned, mutable, copied on load)
```

### Notable decisions

**Spec stored as one JSONB document, validated by Pydantic on read.** A spec version is authored,
validated and published as a unit. Shredding it across a dozen tables would buy query flexibility
we don't need while making versioning and diffing painful.

**Two backends, no abstraction over them.** PostgreSQL or Turso, chosen on the setup page; there is
no default, so an installation that has not chosen is not configured. Turso is an in-process
database that opens SQLite files and speaks SQLite's SQL, so SQLAlchemy drives it through its
SQLite dialect and the schema treats it as SQLite. Nothing was built to make this work:
SQLAlchemy's dialect layer *is* the abstraction, the service layer already speaks only ORM, and the
only place that branches on the backend is `core/db.py:create`. For Turso it does three things:

- **`foreign_keys`**, per connection, because it is off by default and every `ondelete="CASCADE"`
  in the schema is silent without it.
- **MVCC**, once per file (`journal_mode='experimental_mvcc'`, recorded in the file), and
  **`BEGIN CONCURRENT`** for every transaction the app opens. Together they let two units of work
  write at once as long as they write different rows, which is the reason for Turso over SQLite:
  SQLite takes one lock for the whole file, so overlapping background jobs queue behind it. Turso refuses DDL
  in a concurrent transaction, so migrations use an ordinary `BEGIN` and take the file to
  themselves.
- **A small dialect shim** (`core/db.py:_Turso`): pyturso's async dialect predates SQLAlchemy 2.1,
  and its reflection lists Turso's internal bookkeeping tables, which autogenerate would otherwise
  offer to drop.

A Turso file in MVCC mode keeps a `-log` beside the `-wal`, and the stock `sqlite3` tools cannot
open it. A backup is all three files copied with the app stopped, or `VACUUM INTO` from a Turso
connection while it runs. An existing SQLite file opens as it is and switches to MVCC on first
connect; a configured `sqlite+aiosqlite://` URL is read as `sqlite+aioturso://`.

PostgreSQL is what this is deployed on and keeps the better of anything the two do differently;
Turso takes the lesser. Today that is one column, `house_style.uploaded_at`: `clock_timestamp()`
on PostgreSQL, `strftime` to the millisecond on Turso. It decides which upload is in force and
which three are kept, so it must not tie — which rules out `CURRENT_TIMESTAMP`, the obvious SQLite
spelling, because it resolves only to the second. Milliseconds can still tie in principle; they
cannot through the only path that writes this column, where each upload carries a .docx to storage
and successive ones land tens of milliseconds apart.

There are two standing rules, and they are the whole ongoing cost.

**A migration must run on both.** In practice:
`sa.JSON().with_variant(postgresql.JSONB(...), "postgresql")` rather than `JSONB` directly,
`sa.func.now()` rather than `sa.text('now()')`, and `op.batch_alter_table` for anything SQLite
cannot do in place — altering a column, dropping a default. Writing it is mechanical; forgetting it
breaks one backend silently until someone installs it. `tests/test_migrations.py` is the guard: it
walks every revision on a scratch Turso file and compares the result against `Base.metadata`.

**A unit of work opens one session.** A second session opened while the first holds an uncommitted
write cannot see that write, and if it writes the same row Turso fails it on the spot with a
write-write conflict. It does not wait for the first to finish, as PostgreSQL would. The service
layer holds the same discipline for a second reason — a session must not be held across a model
call ([§7](#7-jobs-and-streaming)). Something that needs to write inside a caller's transaction
takes the caller's session (`events.record(..., session=s)`); something that must happen after it
commits is returned for the caller to do, which is how `remove_source` hands back the source it
promoted.

**A row that many units of work write is written after they commit.** On Turso, two transactions
that write the same row cannot both commit, and the loser has done its work for nothing. Most rows
belong to one unit of work at a time. The exception is a case's `updated_at`, which every change to
the case's contents moves, and the parses of a multi-file upload run while the upload is still
adding files. `evidence.touch` therefore registers the write with `db.after_commit`, which runs it in
a short transaction of its own once the caller has committed, retried if it meets another. A
timestamp that orders a list can afford not to be atomic with the work it marks. Anything that
cannot afford that belongs inside the work, and of two writers of it at once, one fails.

**Content stored as rows.** The opposite choice for the opposite reason: blocks are written
constantly and individually, and each needs its own history.

**`revision` is append-only and is the content.** A block has no `value` column — its value is its
latest revision. This is [invariant I](DESIGN.md#i-content-exists-only-after-a-human-accepted-it)
expressed in the schema: there is no field for an LLM to write into. Blame is computed by diffing
consecutive revisions, not stored per character.

**`proposal` rows survive their outcome.** Accepted, edited or rejected, they stay. What the model
suggested and what the human did about it is the audit trail.

**A `proposal` row is also one turn of the conversation about a block.** `remark` is what the author
asked for, and it is written *before* the call — so an instruction survives a model that was
unreachable, the way intake stores a paste before trying to sort it. A turn nobody has answered yet
is `requested` and carries no value, so there is nothing to accept; one a later remark was written
from is `superseded`. Both statuses exist so the transcript can be read off the same rows in
creation order, rather than out of a second table that would have to be kept in step with this one.

`anchor` is where a rewrite records the pins it was held to and any it moved. The column means "span
or whole block", and a rewrite is whole-block, so it would otherwise be null — but *what was fixed
at the time* is provenance worth keeping, because the pin set changes as the author pins and unpins.

**Every model call is logged, in two tables rather than one.** `event` carries the row — what was
called, whether it worked, how long it took, how many attempts — and `llm_exchange` carries the
resolved prompt and the reply, hanging off it by a foreign key that cascades. *Why did it write it
that way* has to be answerable weeks later, and the admin page answers it from these.

The split is because the two are read completely differently: the log is scanned sixty rows at a
time and must stay cheap, while an exchange is kilobytes of the author's material opened one at a
time. A query for the log never touches the payloads, and the cascade means the log's rotation is
the only retention rule either of them has.

`event` deliberately has no foreign key to `document` — a document deleted later should not take
the record of the work done on it — so the exchange's key is the single exception, and for the
opposite reason: an exchange is meaningless without the row it explains.

Because the payloads are the author's material, `LCF_LOG_PROMPTS=false` stops them being written at
all, and the page says which it is. On an installation with no authentication
([BACKLOG §9](BACKLOG.md#9-accounts-and-roles)) that switch is the only thing between a visitor and
every prompt the installation has sent.

**Versions are immutable; documents pin one.** Publishing freezes a version. Without this, editing
a rule silently invalidates every document in progress.

**A question set is the one authored thing that is *not* versioned**, and the contrast is the
reason. A `doc_type_version` is frozen because documents pin it and a rule must not move under work
in progress. Nothing pins a question set: loading one copies its questions into a case, and from
that moment the case owns them. A set is a convenience, not a contract, and versioning it would be
ceremony around a template.

**A candidate carries its own dedupe key.** `value_norm` is stored rather than recomputed because a
unique constraint on `(question_id, value_norm)` is what makes *"never offer a dismissed value
again"* a database guarantee instead of a query everybody has to remember to write.

## 5. LLM integration

### 5.1 Structured output

vLLM supports **guided decoding** (xgrammar/outlines), so a JSON schema is a grammar-level
guarantee rather than a hope. Every structured call:

1. Defines its response as a Pydantic model.
2. Passes the schema as `response_format`, in the form verified below.
3. Validates the result against the model anyway.
4. Retries once with the validation error appended on failure.

**Verified against the running gateway** (2026-09-20), because the parameter form matters and the
wrong one fails silently:

| Form | Result |
|---|---|
| `response_format: {"type": "json_schema", "json_schema": {name, schema, strict: true}}` | **Works.** Schema held exactly |
| `response_format: {"type": "json_object"}` | Valid JSON, but arbitrary shape — not usable |
| `guided_json` at the top level | **Silently ignored.** Returns plain prose, no error |

The last row is why steps 3–4 are not redundant. An endpoint that ignores a constraint returns a
`200` with unusable content, and without local validation that becomes corruption rather than a
logged retry. Never trust the constraint alone.

**Two further constraints the schema itself must carry**, both learned the hard way:

- **Every array needs `maxItems`.** A constrained array has no reason to stop, so the model
  generates rows until it exhausts the context — minutes of work for a table wanting four entries.
  Spec `min_rows`/`max_rows` supply the real bounds; a ceiling covers the rest.
- **Guard against whitespace padding.** A JSON grammar permits unlimited whitespace between
  tokens, and this model routinely exploits it: generations pad thousands of newlines *mid-object*
  and run to the token ceiling without ever closing. Measured on all three calls of a typical
  section.
- **The padding starts where the grammar's next obligation is a name or a value, and nothing said
  in the prompt moves it.** Captured mid-stream, an aborted object is complete up to such a point:
  after a closed array, before `"confidence"`; inside a list element, after `"question": "…"` and
  before `"why"`; or — on a table block — immediately after `"value":`, before the array opens at
  all. Unlimited whitespace is the one continuation always permitted there, and the model takes it.

  What was tried against the deployment host, because most of it looks like it should work:

  | Tried | Result |
  |---|---|
  | Four promptings to answer compactly, in the system and the user message | **No effect.** 4 of 4 each |
  | Dropping the last field, or the last two, from `draft_section` | **No effect.** 4 of 4 each |
  | Making the trailing fields optional rather than required | **Worse.** The stall moves *inside* a list element, where closing the object would silently drop entries |
  | Dropping `minItems` so an empty table is grammatical | **No effect.** 3 of 3 either way |
  | Reordering so the short fields come first | **0 of 12** on a prose block — and on a *table* block the stall moved in front of `value`, both attempts produced nothing, and the author got an error instead of a draft |

  The last row is the one worth keeping, and it is why `draft_response_schema` asks for `value`
  first: **field order does not decide whether a generation stalls, it decides what a stall costs.**
  Whatever comes first is written before there is anything left to stall on, so the answer goes at
  the front and the fields a reader can do without go behind it. The order that reads better — a
  score and a provenance list before the draft they describe — is the one that loses the draft.

- **The retry works because of the echo, not the instruction.** Its user message asks for compact
  JSON, and that wording changes nothing on a first attempt; what recovers the call is the
  *assistant* turn carrying the collapsed partial, which the model finishes. Worth knowing before
  anybody tries to save the second call by moving the instruction earlier.

- **So a stall at the tail is closed off, and every other one is retried.** Where the only open
  structure is the root object, the answer is whole and the newlines stand where a later field name
  would have gone: `_closed_at_root` supplies the `}` and the call costs one generation instead of
  two. Where anything else is open, closing it would invent structure — a draft silently two gaps
  short is worse than a retry, because gap detection is the product — so the retry runs. Which
  fields may be missing is named per call (`complete_json(optional=…)`) rather than read off the
  schema, because moving a field out of `required` changes where the model stalls, measured above,
  and for the worse.

- **A grammar that forbids the honest answer is the one thing that makes this fatal.** A table's
  `min_rows` became `minItems`, so with nothing supplied the model could neither emit the empty
  array nor invent rows, and padded *before* `value` — too early for anything to close off, and the
  author got an error where a draft should be. `min_rows` is now a floor only when there is material
  to fill the rows from (`schemas.block_value_schema`); dropping it outright was tried and is worse,
  because with answers to draw on the floor is what stops the model preferring a gap to reading
  them. Row bounds are checked at the gate regardless.

#### The padding is vLLM's bug, and the fix is a serving flag

The cause is upstream and known: xgrammar compiles the schema without a whitespace bound, so its
FSM has an **unlimited whitespace self-loop at every JSON value position**, and a model that puts
high probability on a newline there takes it until `max_tokens`. Confirmed locally — with the guard
lifted, a generation ran the full 4096 tokens in 98 seconds and emitted one unbroken run of 10,081
whitespace characters without closing the object.

The fix is `disable_any_whitespace`, which is `max_whitespace_cnt = 0`, and on this build it is
**engine-level only**:

```
vllm serve <model> --structured-outputs-config '{"backend":"xgrammar","disable_any_whitespace":true}'
```

Setting it per request does not work and does not say so. `{"structured_outputs":
{"disable_any_whitespace": true}}` alone is a 400 — the validator wants a constraint in the same
object — and moving the schema in beside it as `structured_outputs.json` is **accepted and silently
ignored**: measured, still a 4,091-character whitespace run. That is the same trap §5.2's table
records for `guided_json`, and the reason the result is validated locally no matter what the
request claimed.

So the guards here are not a workaround for a mystery. They are what keeps the application working
on a server started without that flag, and the flag is the actual repair — set it where vLLM is
launched and every guard above becomes redundant rather than load-bearing.

Because the padding happens inside the object, no amount of token budget fixes it — the object
never closes. So requests are **streamed**, with two aborts:

| Guard | Effect |
|---|---|
| Stop when brace depth returns to zero | The object is complete; everything after is padding |
| Abort on a whitespace run outside a string | The pathology has started and will not terminate |

An aborted call is retried immediately with a compacted echo of what came back. The retry succeeds
in practice, and catching the pathology early is what makes the difference between a section
drafting in **16 seconds and in nearly three minutes** — measured, same section, same model.

**Every answer is checked against its schema on arrival** (`llm/conform.py`), over the subset of
JSON Schema the calls use: `type`, `required`, `enum`, `minItems`, `maxItems`,
`additionalProperties: false`. An endpoint that does not support `json_schema` rarely refuses it;
it answers with JSON of its own design, which read with `.get()` and defaults would become an empty
draft. A mismatch is handled like unparseable output — one retry naming what was wrong, then a
visible failure. Two leniencies, where strictness would only discard good work: extra properties
are dropped, and an array past `maxItems` is cut to length.

Whether an endpoint honours a schema at all is a health check, not a discovery made mid-draft.
`provider.honours_schema` makes one short call whose schema allows a single word the model would
never choose unprompted; Admin and the setup page report the result, cached for ten minutes.

Independent blocks are drafted **concurrently** under `LCF_LLM_CONCURRENCY`, so a section costs
its slowest block rather than the sum of them.

### 5.2 Call taxonomy

Per [DESIGN §6.3](DESIGN.md#64-narrow-calls-flexible-context), every call answers one question and
returns one schema. The complete set:

| Call | Scope | Returns |
|---|---|---|
| `map_evidence_to_sections` | intake blob + section list: title, purpose, block names, questions | evidence → section assignments, confidence |
| `caption_images` | ≤ image budget | caption per image |
| `prefill_answers` | one section's questions + mapped evidence | proposed answers, or "ask the user" |
| `draft_section` | one section: spec, style, answers, evidence | block proposals + open gaps + unsupported claims |
| `revise_block` | one prose block + the author's remark + their pinned passages + earlier remarks | the block rewritten + rationale |
| `discuss_block` | one prose block + its material + the discussion so far | free text, never content |
| `evaluate_check` | one LLM check + referenced blocks | pass/fail + reason + confidence |
| `evaluate_consistency` | one criterion across 2–n sections | pass/fail + reason + evidence refs |
| `summarize` | one section or the evidence pool | compact standing summary for later context |
| `answer_from_chunk` | one authored question + one chunk | found, value, quote, confidence |
| `answers_from_chunk` | the same, for a question with several answers | found, and a list of value, quote, confidence |
| `propose_pattern` | real example values + the question | a regular expression, and what it matches |
| `propose_keywords` | the question + the material's language | terms to search for, each with a reason |
| `propose_criterion` | one section of a draft type, optionally one of its questions | a criterion: mentions or rubric |
| `propose_questions` | one section of a draft type: purpose, guidance, blocks, its questions | one to five questions, each with the block it feeds |

Each call has a fixed response schema, a prompt frame in `llm/prompts/`, and test fixtures. **A
new one requires a design decision** — the pressure to add "just one more
general-purpose call" is exactly what this table exists to resist.

`revise_block` took the slot an unbuilt `suggest_span` held, and subsumes it rather than displacing
it. A pin is the inverse of a scope: pinning everything but one span *is* a span-scoped
instruction, so the mechanism that holds a settled passage would also serve a suggestion aimed at
one. What it does not supply is the way to *show* such a suggestion inline, which is a UI question
and lives in [§6](#6-working-on-a-prose-block).

The last three belong to the evidence desk, and they split into two species that the table above
does not distinguish but the rule does:

| Species | Calls | Bound by |
|---|---|---|
| **Finding** | everything above, plus `answer_from_chunk`, `answers_from_chunk` and `caption_images` | `never_invent.md`, composed last; a quotation verified against its source before anything is stored |
| **Authoring** | `propose_pattern`, `propose_keywords`, `propose_criterion`, `propose_questions` | Verification or confirmation *before the output is data* — `fullmatch` against the supplied examples, or a person ticking the terms |

The distinction matters because the contracts are genuinely different. A finding call's output
becomes a candidate, so it is held to the author's own words. An authoring call's output becomes a
**parameter** — a regex, a word list — which is inert until a run uses it and which a person has
looked at in between. Listing all eleven as peers would invite the next authoring call to be
quote-verified for symmetry, and the next finding call to skip verification for the same reason.

Composition lives in `engine/` and in the services, in ordinary Python.

### 5.3 Context budget

Output scope is fixed and narrow; input is kept small by what each call is given, rather than by a
token count at call time:

1. **Drafting and rewriting** get the section spec, resolved style, confirmed answers, the passages
   filed under that section, and the sections it depends on — never the whole paste.
2. **Intake** reads a paste in parts (`ingest/split.py`): about `LCF_INTAKE_CHUNK_CHARS` characters
   each (12,000 by default), cut within ± `LCF_INTAKE_CHUNK_TOLERANCE` percent at the best boundary
   the window offers — a blank line, then a line break, then a sentence end — and never just after a
   heading or a line ending in a colon. Each part is sorted by its own call with its own passage
   ceiling, and the results are merged with duplicates dropped. A section's answers are proposed
   from its passages and the parts they came from, at most three. Both settings are on the setup
   page. The default is measured, not a context limit — gemma-4-26b serves 131k tokens. With the
   4D notes inside 20,000 characters of unrelated text, parts of 6,000 and 12,000 filed the same
   15–16 passages across all five sections; the whole text in one call filed 12 and missed a
   section. A model asked to point out every relevant passage grows less thorough as the text
   grows, well inside its window.
3. **Nothing is cut off silently.** A part that reached its passage ceiling, and text past
   `LCF_INTAKE_MAX_PARTS` parts, are reported on the intake card.
4. **Discussing a block** sends the last 16 messages; the evidence desk works from chunks by
   design.
5. Images: only for `uses_images` sections, within the per-call budget
   (`LCF_LLM_MAX_IMAGES_PER_CALL` — config, because it is a model property that will change).

`LCF_LLM_CONTEXT_WINDOW` is reported on the admin page and not otherwise enforced: with the bounds
above, the largest request is a fraction of a 32k window.

### 5.4 Prompt assembly

Prompts are **composed, never authored by users** ([DESIGN §5.8](DESIGN.md#58-instructing-the-model)).
`llm/prompts/` holds the task frames and the system style default, versioned with the code. A
`draft_section` prompt is assembled in fixed order:

| # | Part | Source |
|---|---|---|
| 1 | Task frame | `llm/prompts/draft_section.md` — ours, fixed |
| 2 | Resolved style | system default → doc type → section |
| 3 | Section spec | title, description, guidance, block definitions |
| 4 | Requirement targets | **rendered from the section's own checks** |
| 5 | Exemplars | fact-fenced, if the doc type has any |
| 6 | Runtime data | confirmed answers, mapped evidence, current content |
| 7 | Output schema | Pydantic → `guided_json` |
| 8 | The never-invent rule | composed **last**, so nothing above softens it |

Part 4 is the one that costs nothing and does the most: a `mentions` requirement is rendered as an
explicit target, so the model is told what it will be graded on by the very check that will grade
it. There is no second place to keep those instructions in sync.

Part 8 is not overridable:

> Never invent facts. If a requirement cannot be satisfied from the supplied evidence, emit a gap,
> not a draft.

Enforced by ordering and covered by a test that composes a hostile doc-type style and asserts the
rule still terminates the prompt.

The assembled prompt is **stored with the call** (`llm_exchange`) and readable on the admin page,
as well as viewable per section in the spec editor before any document exists. The rule builder cannot edit it — but they cannot debug guidance they cannot see.

#### Exemplar leakage

Exemplars carry facts from a different case. A proposal sharing a distinctive n-gram with an
exemplar it was shown is flagged for review rather than presented as a clean draft — cheap to
compute, and it catches the specific way few-shot prompting fails.

## 6. Working on a prose block

A block-level accept or decline settles a draft in one gesture, which is the right shape when the
draft is right. When it is nearly right, the author has something to say about it — *shorter*, *drop
that sentence*, *this part is finished, leave it alone* — and a single Accept/Decline cannot carry
that. So a section gets a third lane, the **assistant**, beside the text rather than under it: the
author reads the block and talks about it without scrolling between the two. Every block that holds
content of its own can be worked on there — prose, lists, tables and field sets; only image
references cannot. A rewrite of a list or a table comes back in the block's own shape, and is
compared with what the block holds by reading both as text, fields and columns by their labels.

Where the screen has room, the middle lane sits in the middle of it, with equal columns either
side — the rail on the left, the assistant on the right — so opening or closing the assistant
(closed until ✦ on a block opens it, and open only for that page) fills or empties a column and
moves nothing else. Every page with a rail is centred the same way. On narrower screens the lanes pack left
instead, and the rail folds to its step numbers to leave the assistant its width.

The lane holds one conversation per block, and two ways of having it:

| Mode | What the assistant does | What it can change |
|---|---|---|
| **Rewrite** (default) | Answers a remark with the whole block rewritten, as a proposal | The block, once the author accepts |
| **Discuss** | Talks: ideas, questions back, alternative wordings, what is weak or missing | Nothing. A reply is never content |

Rewrite is strict because its output can become content: a schema-constrained call, holding the
author's pins, under the never-invent rule. Discuss is free because its output cannot: an
unconstrained chat call, without the never-invent frame — told only to say plainly when a suggestion
goes beyond the material. The author carries anything worth keeping across by hand, or asks for it
as a rewrite. Keeping that boundary in the data rather than the prompt is why the two modes store
differently.

| Concern | Mechanism |
|---|---|
| A settled passage | A `block_pin` row holding the text. Rendered into the draft as `<mark>` **by the server** |
| A first draft | Decided in a card above its block, like every other kind of block — not in the lane |
| Asking for a change | A remark, stored as `proposal.remark` before any call, then a `revise_block` job |
| A remark about one passage | The selected text, stored as `proposal.anchor.focus`; the call changes only that passage |
| A follow-up remark | The last few remarks and what became of each are part of the call |
| Reading a rewrite | A word-level diff against the block's current text, or the clean text with pins marked |
| Holding a pin | `llm/quoting.py` checks every pin against the answer; one retry naming what moved |
| Accept / reject | Unchanged — HTMX `POST` to `/proposals/{id}/accept`, which appends the revision |
| Editing by hand | Unchanged — the textarea and its Save button stay exactly as they were |
| The rewrite transcript | The block's `proposal` rows in order: each remark and what came of it |
| The discussion | `block_message` rows. A reply is written into its row as it streams, and the lane polls it |

### Why the discussion is its own table

A `proposal` is something that can be accepted; a discussion reply must not be. Storing replies as
proposals with a status that happens never to be accepted would put invariant I one forgotten
`WHERE` clause from being broken. A separate table makes it structural: there is no path from a
`block_message` to a revision.

### Why this is not a framework

The lane needs a few facts the server cannot have: **what the author just selected**, which block
and mode they are looking at, and anything typed and not yet sent. `static/assistant.js` reads the
selection from a textarea or a rendered draft, remembers block and mode per section in
`sessionStorage`, and carries an unsent remark across a redraw. Everything it shows is
server-rendered: the marks, the diff, the transcript and the markdown of a reply (rendered with
`html` disabled, because a reply is untrusted text). That is why this repo still has no build step.

Everything else in the UI is plain server-rendered HTML with HTMX swaps. The few behaviours that
are not worth a round trip — the dirty-form tracker, the scrollspy, the dropdown placement — are
small vanilla scripts in `static/`, not a framework.

### The page holds still

Every action answers with a region re-rendered from the database, and a region replaced wholesale
leaves the browser's own scroll anchoring with nothing to hold on to. `static/steady.js` measures
one element before each swap — the one the action came from, or the first thing on screen — and puts
the same element back at the same height after it. It finds the element again by id or block key,
or failing that by what it is: its tag, what it posts to, its name or heading, counted among the
elements that look the same, so a row added above it does not throw the count. Sticky lanes are
never measured, since they do not move. Lane actions answer with the lane alone, so asking,
pinning and discussing never redraw the text being read.

A redraw must not lose typing either. Every form marked `data-dirty` that is not the one being sent
is read out before a swap and put back after it, matched by what it posts to and its identifying
hidden fields. If the server's copy changed meanwhile — a proposal accepted into the block being
edited — neither version is dropped silently: the new one shows, with a choice to put the author's
back. A form that no longer exists after the swap leaves its text in a notice to copy, and leaving
the page with unsaved work asks first. "Saved" is said once, by the form just saved, and fades.

Confirmations use the application's own dialog (`static/confirm.js`) for every `hx-confirm` and
for plain forms carrying `data-confirm`, with the confirming button named after the action.

### A pin is text, not a position

Offsets would be the obvious representation and they are the wrong one: a pin's purpose is to
survive a rewrite, so by the time it matters the text around it has moved and the offsets are void.
Storing the passage itself makes resolving a pin a search of whatever the author is looking at —
the block's content, or a draft they have not accepted — and makes a pin taken from an unaccepted
draft work without anchoring it to something that is not yet content.

It also sets where strictness belongs. Verification (`quoted_from`) forgives reflowed whitespace,
because a model reflows what it reproduces and rejecting a good rewrite over a line break would be
absurd. Highlighting matches exactly, case aside, because a highlight that guesses marks the wrong
words. A pin whose passage is in neither the content nor the live draft is shown struck through: the
author edited it away by hand, and a pin silently constraining text nobody can see is worse than
saying so.

### A rewrite that breaks a pin is shown, not refused

The retry hands the model the passages it dropped, by name, and that recovers it in practice. A
second failure still produces a proposal, carrying a blocker line naming what accepting it would
lose. Refusing outright would be the stricter-looking choice and the worse one: a proposal is not
content, so nothing is at risk, and discarding a rewrite that is right apart from one sentence costs
the author more than a warning does.

### Still not built

TipTap, and the thing it is actually for. Decorations mark ranges *without* altering the document,
which is precisely an inline suggestion — visible, hoverable, not yet content — and that is a
different feature from this one: a **span** proposal with a hover card, rather than a whole-block
rewrite the author reads and answers. The blame view wants decorations too. Both are
[BACKLOG §4](BACKLOG.md#4-span-suggestions-and-the-editor-island); neither is needed to pin a
passage or ask for a change, which is why neither was built to do it.

Table paste ([DESIGN §14.3](DESIGN.md#143-tables-are-pasted-not-typed)) is server-side today: the
clipboard text goes into a textarea and `web/forms.py` parses it.

## 7. Jobs and streaming

LLM work is slow enough to need progress and cancellation, not slow enough to need Celery.

- A `job` row carries `status`, `step`/`total`, `message`, `result`, `error`.
- v1 runs work **in-process** as an asyncio task started at enqueue. Because the state is a row
  rather than memory, splitting it into its own process later is a deployment change, not a
  rewrite — that is when `SELECT … FOR UPDATE SKIP LOCKED` and `LISTEN/NOTIFY` become worth adding.
- Each job opens **its own session**. It outlives the request that queued it and must not borrow
  that request's transaction.
- **A restart closes off what it interrupted.** In-process work dies with the process, and what it
  left half-done would wait forever: a remark blocking the next one, a reply stuck "writing", a
  source stuck "queued". At startup `jobs.recover()` marks those failed (a reply keeps what it had
  written, marked as cut off), so each can be asked again. It runs only with the worker in-process.
- Progress reaches the browser by **polling**, once a second, in server-rendered HTML. The card
  asks for itself again until the job finishes, then returns an element that loads the finished
  region into place.

**This replaces SSE, which was the original decision and failed in practice.** `htmx-ext-sse`
wants the element carrying `hx-trigger="sse:done"` to be a *descendant* of the one carrying
`sse-connect`; with both on one element the listener is registered before the source exists. The
job completed correctly and the page sat on "Working…" indefinitely — and nothing on the server
said anything was wrong.

Two reasons polling is the better call here and not merely the working one:

| | |
|---|---|
| **Verifiable** | The whole chain can be walked with `curl` — POST, each poll, the completion element, the final region. The SSE version could only be tested by opening a browser, which is how it shipped broken. |
| **Cheap at this scale** | A 15-second job costs ~15 requests against a primary key. That is nothing, and it removes a vendored extension and a dependency. |

A stuck spinner over finished work is the worst failure mode this feature has: it tells the user
the opposite of the truth. Worth a duller mechanism.

What this buys, measured: the draft request returns in **54 ms** instead of blocking for the
length of the generation. The work continues if the browser goes away, and reopening the section
rejoins the running job rather than offering a second one.

Independent calls within a job run concurrently under a semaphore sized to what the LLM host
tolerates. The final assessment is naturally parallel across checks.

## 8. Object storage

| Bucket | Holds | Lifecycle |
|---|---|---|
| `lcf-uploads` | Images and any uploaded files | Deleted with the document |
| `lcf-templates` | docx templates, logos, fonts | Versioned with the doc type |
| `lcf-exports` | Rendered docx | Retained |

Postgres holds metadata and content; S3 holds bytes. Downloads are presigned URLs, so the app never
proxies file payloads.

## 9. Route surface

Server-rendered pages return HTML; the same service functions are exposed as JSON where scripting
is plausible. Both are thin.

```
# Rule builder
GET   /doc-types                          list, with how many documents pin each
GET   /doc-types/new                      editor on a skeleton that publishes
GET   /doc-types/{key}/versions/{v}       what this type demands, in prose
GET   /doc-types/{key}/versions/{v}.yaml  YAML out  (declared before the route above)
GET   /doc-types/{key}/edit               editor, opened as version v+1
POST  /doc-types/check                    parse + model + lint, publishing nothing
POST  /doc-types/publish                  publish a new version
POST  /doc-types/import                   YAML in → opens in the editor
GET   /doc-types/{key}/versions/{v}/template/starter   generated from the spec
GET   /doc-types/{key}/versions/{v}/template           what is attached
POST  /doc-types/{key}/versions/{v}/template           upload; lints, refuses on problems
POST  /doc-types/{key}/versions/{v}/template/remove
GET   /doc-types/{key}/versions/{v}/template/card

# Creator
POST  /documents                          {doc_type_id, version} → the guided flow
GET   /documents/{id}/guide               resume: the first step still waiting on the author
GET   /documents/{id}/guide/material      paste and sort
POST  /documents/{id}/guide/material      paste text → intake job
GET   /documents/{id}/guide/s/{key}/{step}             q-{question} | write | check
POST  /documents/{id}/guide/s/{key}/q/{question}       confirm, edit or skip → next step
POST  /documents/{id}/guide/s/{key}/complete           → the next section still open
GET   /documents/{id}/guide/quality-check  the full check over the whole document
GET   /documents/{id}/guide/export        the deliverable
GET   /documents/{id}/record              behind the scenes: filing, decisions, checks by name
GET   /documents/{id}                     flow overview: section states, open work
POST  /documents/{id}/intake              paste text (images later) → job
GET   /documents/{id}/intake/panel        where the material landed
GET   /documents/{id}/sections/{key}      the working surface
POST  /documents/{id}/sections/{key}/answers
POST  /documents/{id}/sections/{key}/draft                      → job
POST  /proposals/{id}/accept              → new block HTML
POST  /proposals/{id}/reject
PATCH /blocks/{id}                        direct user edit → revision
POST  /documents/{id}/sections/{key}/blocks/{block}/pins     settle a selected passage
POST  /pins/{id}/remove                   let a rewrite change it again
POST  /documents/{id}/sections/{key}/blocks/{block}/revise   remark [+ focus] → job (prose only)
POST  /documents/{id}/sections/{key}/blocks/{block}/discuss  a message → streamed reply job
POST  /documents/{id}/sections/{key}/blocks/{block}/discuss/clear
GET   /documents/{id}/sections/{key}/messages/{message}      one reply, as far as it is written
GET   /documents/{id}/sections/{key}/assistant                the lane on its own
POST  /documents/{id}/sections/{key}/complete
POST  /documents/{id}/assess                                    → job
GET   /documents/{id}/blame
POST  /documents/{id}/export/{format}     json | markdown | docx

# Evidence desk — the full surface is in EVIDENCE-DESK.md §10
GET   /evidence                           cases, and opening one
GET   /evidence/{case}                    the desk: gather · formulate · find
POST  /evidence/{case}/sources            multipart, many files → a parse job each
POST  /evidence/questions/{id}/pattern    examples → a verified pattern → its matches here
POST  /evidence/{case}/run                                        → job
GET   /evidence/{case}/export.json|.md    the accepted findings, with provenance

# Jobs
GET   /jobs/{id}/card                     one poll (see the jobs section)
```

### The guided flow

A document is written as a sequence of steps: the author's material, then each section in
dependency order — its questions one at a time, the writing, the section's checks — and last the
full check, then the export. The rail lists the same steps and any of them can be jumped to. Where the
author is is not stored; `web/guide.py` derives it from the document, so leaving and coming back
lands on the first question nobody has settled. Skipping an optional question stores an empty
answer, which is what marks it as seen; a required one is not let past empty.

The guided pages and the section workspace are two views over the same routes. An action they
share — saving a block, accepting a proposal, a drafting job finishing — answers with whichever
view it was made from, read from the `HX-Current-URL` header HTMX sends, so no route exists twice.
A step that moves the author on answers with the next step and pushes its URL.

The writing step is one form. Each block's fields carry the block's key as a prefix, so one post
saves the whole step: a block that changed gets a revision, one that did not gets none, and a draft
still showing is accepted as its fields now hold it — the button that sends this says *Accept
draft and continue*, and an edit made first is recorded as accepted-edited. A draft is shown in the
block's own fields rather than as a separate card, so it is read where it will stand and can be
corrected before it is accepted. The assistant's questions about a block are shown under that block
until it holds content with no draft pending.

What the author needs to decide is on the steps. What explains how the assistant got there —
where each passage was filed and why, the decision log, every check by name — is on
`/documents/{id}/record`, and the gate on the finish step speaks in reasons and sections rather
than check names.

`GET /documents/{id}` is deliberately rich — one request renders everything the flow needs, so the
page never assembles truth from five endpoints.

## 10. Sequence — drafting one section

```mermaid
sequenceDiagram
    participant U as Creator
    participant W as Web (FastAPI)
    participant S as Services
    participant J as Worker
    participant L as vLLM
    participant D as Postgres

    U->>W: POST /sections/d4/answers
    W->>S: save_answers()
    S->>D: insert answers
    S-->>W: required answered → drafting unlocked
    W-->>U: HTML swap: draft button enabled

    U->>W: POST /sections/d4/draft
    W->>S: request_draft() → job
    W-->>U: HTML: job card, polling once a second

    J->>D: claim job, load spec + style + answers + evidence
    J->>J: context budget: raw evidence or summary?
    J->>L: draft_section (guided_json)
    L-->>J: proposals + gaps + unsupported
    J->>J: validate · normalise markdown to subset
    J->>D: insert PROPOSAL rows (no content written)
    J->>D: deterministic checks → check_results
    J->>D: job status = done

    U->>W: GET /jobs/{id}/card (the poll that sees it finish)
    W-->>U: element that loads the section back in
    U->>W: GET /sections/d4
    W-->>U: proposals as decorated spans, gaps as a form
    U->>W: POST /proposals/{id}/accept
    W->>S: accept() → append revision
    W-->>U: HTML swap: block now has content
```

Note where content appears: **only** at the final accept.

## 11. Configuration

All settings come from the environment via `pydantic-settings`. See
[`.env.example`](../.env.example) for the full set with neutral placeholders; `.env` holds the real
values and is git-ignored.

Values that are not credentials but *model properties* — notably
`LCF_LLM_MAX_IMAGES_PER_CALL` and the context window — are configuration rather than constants,
because they change when the model does and the batching logic must read them rather than assume.

Two settings are policy rather than plumbing, and belong to whoever runs the installation rather
than to whoever wrote it. `LCF_EVENT_LOG_KEEP` bounds the activity log, which nothing else bounds
and which grows with every model call. `LCF_LOG_PROMPTS` decides whether that log keeps what the
assistant was asked and answered — diagnosis against the author's material, on a page with no
authentication. Neither has a right answer we could pick for them.

## 12. Library shortlist

Nothing here should be written by hand if a proven library exists.

### Core

| Need | Library | Why this one |
|---|---|---|
| Spec validation | **Pydantic v2** | One model definition serves validation, OpenAPI and LLM schemas |
| YAML round-trip | **ruamel.yaml** | Preserves comments and ordering — essential if specs are git-tracked |
| Spec version diff | **DeepDiff** | Structural diff of two spec documents, ready to render |
| Dependency order | **`graphlib.TopologicalSorter`** | Stdlib. Ordering *and* cycle detection for `depends_on`, free |
| Settings | **pydantic-settings** | `.env` → typed config |

### Content

| Need | Library | Why this one |
|---|---|---|
| Markdown parse/restrict | **markdown-it-py** | CommonMark with a token stream — whitelisting the subset is a filter, not a regex |
| Markdown extensions | **mdit-py-plugins** | Only if we ever need more than the subset |
| HTML sanitising | **nh3** | Rust `ammonia` bindings; `bleach` is deprecated |
| Span diff for blame | **diff-match-patch** | Character-level diffs designed for exactly this; stdlib `difflib` if line-level suffices |

### Editor

| Need | Library | Why this one |
|---|---|---|
| Rich text | **TipTap v2** (vanilla, no React) | ProseMirror with a sane API; decorations are first-class |
| Markdown bridge | **tiptap-markdown** | Serialise to the same subset the server enforces |
| Change tracking | **prosemirror-changeset** | Only if accept/reject needs to survive concurrent edits |
| Bundling | **esbuild** | One command, no framework, no config file |

### LLM

| Need | Library | Why this one |
|---|---|---|
| Client | **openai** SDK | vLLM speaks it; `extra_body` carries `guided_json` |
| Structured output | Pydantic + `guided_json` | **instructor** is an option but adds a layer over something vLLM already guarantees |
| Token counting | **tiktoken** or the model's tokenizer | Needed for a real context budget, not a guessed one |
| Images | **Pillow** | Resize and normalise before vision calls; keeps payloads sane |

### Output

| Need | Library | Why this one |
|---|---|---|
| docx from template | **docform** | Jinja in a real Word file; designers keep control of branding. `{%tr %}` and `{%p %}` are why: a repeating row is the one thing python-docx cannot do against a designed table |
| docx internals | **python-docx** | Underlies docform; direct use for the plain renderer and for generating the starter template |
| Markdown → RichText | **markdown-it-py** | Prose blocks are markdown, and `{{ }}` would print the asterisks. Token stream in, runs out ([§16.3](#163-prose-is-markdown-and-word-is-not)) |
| Rich markdown → docx | **pypandoc** + `reference.docx` | Only if docform's RichText proves too limited for prose formatting |

### Infrastructure

| Need | Library | Why this one |
|---|---|---|
| Job queue | In-process asyncio over a `job` row | `SKIP LOCKED` is not needed until the worker is its own process ([§7](#7-jobs-and-streaming)); the job row is needed for progress and audit regardless |
| S3 | **boto3** | versitygw patterns already exist next door |
| Migrations | **Alembic** | |
| Job progress | Polling a server-rendered card | Not SSE — [§7](#7-jobs-and-streaming) |
| Test async | **pytest-asyncio** | |
| LLM fixtures | Monkeypatched typed calls | `llm/calls.py` is the seam; substituting there tests composition without asserting anything about HTTP |

### Ingest — the evidence desk

Reasoning in [EVIDENCE-DESK §4.2](EVIDENCE-DESK.md#42-the-parsing-decision) and
[§6.4](EVIDENCE-DESK.md#64-ranking-the-chunks). The common thread: every one of these resolves from
a wheel at install time and fetches nothing at runtime, which is what [§1](#1-shape-one-service)
requires of a service on a network with no egress.

| Need | Library | Why this one |
|---|---|---|
| PDF text and images | **pypdf** | Pure Python, per-page text, `page.images`. No model weights |
| Word | **python-docx** | Already here for rendering; read as well as written |
| Email | stdlib `email` + **mail-parser-reply** | Thread splitting and signature/disclaimer stripping in thirteen languages, German tested. The messiest input and the likeliest |
| Pattern matching | **regex** | It takes a `timeout` and `re` does not. A model-written pattern runs over megabytes of somebody else's text |
| Lexical ranking | **bm25s** | Needs only `numpy`; bundles stopword lists for fourteen languages rather than fetching NLTK's |
| Stemming | **PyStemmer** | Snowball. German compounds and plurals are the normal case here |
| Language detection | **py3langid** | Model is a file in the package — nothing to download, nothing to pre-fetch |
| Images | **Pillow** | Thumbnails, EXIF orientation, and shrinking before a vision call |
| Layout, tables, OCR | **docling** | Better than the above at PDFs, and **not declared as a dependency or an extra**: it downloads model weights on first use, and declaring the extra moved locked versions for installations that would never install it. Added by the deployer with `uv pip install docling` |

### Later, if ever

| Need | Library | When |
|---|---|---|
| Tokenizer | **tiktoken** or the model's own | A real context budget, and a chunk budget in tokens rather than characters ([BACKLOG §6](BACKLOG.md#6-context-budget)) |
| `.msg`, `.xlsx` | **extract-msg**, **openpyxl** | Somebody is sent one. Each is a module behind the existing dispatch |
| Git sync | **dulwich** | Pure-Python, no libgit2 — if export/import ever proves insufficient |

## 13. Testing

| Layer | Approach |
|---|---|
| Spec model | YAML → model → YAML round-trip; linter rejects malformed specs |
| Deterministic checks | Pure functions, table-driven, no LLM, no DB |
| State machine | Readiness and staleness propagation over the example specs |
| Markdown subset | Property test: normalise(arbitrary markdown) ∈ subset |
| Services | A real database, no HTTP |
| Composition | Recorded LLM responses via respx; assert merge logic and proposal creation |
| Live LLM | Small suite against the real host, run on demand, not in CI |
| Rendering | Render a known document; assert docx contains expected text and images |
| Parsers | Fixture files **generated in Python**, so the content asserted against is known; a committed binary is a file nobody can read in a diff |
| Chunking | Property tests: nothing lost, `source.text[char_from:char_to]` is exactly the chunk, the budget holds |
| Extraction | Monkeypatched `answer_from_chunk`; tier order, dedupe, re-run semantics, and a funnel whose numbers reconcile |
| Boundaries | Assert `spec/`, `engine/` and `ingest/` import no database, storage or service, and that `render/` and `engine/` do not import each other |
| Activity log | Its **own scratch Turso file**, not the configured database — see below |

"A real database" means the one from `.env`, which is also a real installation's. Almost every test
owns rows and cleans up the rows it made, which is safe. The event log is the exception, because
rotation is a claim about the *whole table* — keep the newest N — so a test for it has to own the
table rather than some rows in it, and pointed at the configured database it deletes the
installation's activity. `tests/test_events_log.py` therefore builds its own Turso file per test,
and asserts that isolation rather than trusting it. Anything else that acquires a table-wide
operation belongs on the same footing.

The parts that must be right — deterministic checks, the state machine, composition, the parser, the
chunker, the pattern tier — are all testable without a model. That is by design. If the flow can only
be tested by talking to an LLM, the architecture has failed.

## 14. Build order

1. Spec model, linter, YAML round-trip. No web, no DB.
2. Postgres schema + Alembic. Documents, sections, blocks, revisions.
3. Deterministic checks, state machine, staleness. **Walk a 4D end to end with typed content and
   no LLM.**
4. Server-rendered flow UI with HTMX: sections, questions, plain editing.
5. LLM provider, `draft_section`, the proposal model. Block-level accept/reject first.
6. The editor island: TipTap, span proposals, decorations, blame.
7. Intake: paste + `map_evidence_to_sections`; images and captioning.
8. Assessment: LLM checks, quality criteria, gate report.
9. Export: JSON, then Markdown, then docx with template linting.
10. Spec editor UI for the rule builder.

Steps 1–5 and 7–10 are done; drafting, assessment and intake all run as background jobs. Step 6
split in two. The half that answers *what does an author do with a draft that is nearly right* is
built, and needed no framework ([§6](#6-working-on-a-prose-block)): a prose block can be talked
about, with settled passages held verbatim through each rewrite. The half that wants ProseMirror —
inline span suggestions, and blame as decorations — is still [BACKLOG §4](BACKLOG.md).

Step 7 grew an eleventh step the list did not anticipate, because paste turned out to be the wrong
gesture for the material people are actually sent: the **evidence desk**
([§17](#17-the-evidence-desk)), which reads files, and which is where image upload and captioning
landed as well.

**A spec has two editors, and one model.** The YAML editor is the direct one: a textarea, and an
honest answer to *is this valid?* before publishing. `doc_types.review()` runs the same parse, the
same Pydantic model and the same linter the publish runs, and reports all three failure modes as one
list. The **structured builder** ([§15](#15-the-structured-spec-editor)) is the same spec as forms,
for the quality manager who has to define a document type and has never read a spec file — a
server-held draft, edited a field at a time, published through the same `doc_types.publish`. Neither
editor has its own idea of what a valid spec is, and a test asserts a draft built entirely through
forms round-trips through YAML unchanged, because specs are meant to stay git-trackable.

Alongside both is a **read view** that renders what a type demands in prose, with every check
rendered by `spec/describe.py` — the same function that composes that check into the drafting prompt,
so the page cannot drift from what the model is told. The builder renders unpublished drafts through
that same view, and exposes the assembled drafting prompt read-only, which [DESIGN
§5.8](DESIGN.md#58-instructing-the-model) had promised and nothing had built.

**Intake stores nothing the author did not write.** A mapping is a quotation plus a section key, and
the quotation is verified against the paste before the row exists (`llm/quoting.py`, shared with the
judged checks). A pre-filled answer is stored as `source: proposed`, shows the words behind it, and
does not satisfy a required question until a person saves it — so drafting still waits for a human,
exactly as it did before intake existed.

**Every paste says what came of it.** Each one opens to its passages by section, the reason for
each, the answers read from them and whether they are confirmed, and the whole paste with the used
passages marked — built from the stored links and answers rather than the job's result, so it holds
after a reload. A passage on a section page can be shown in its paste (the text around it muted),
and taken out of a section it does not belong to. An answer confirmed unchanged keeps the words it
was read from, so its source survives being accepted.

**Sections, questions and blocks of content are numbered** `S3`, `S3-Q2`, `S3-C1`, by their order
in the document type (`presenters.ref`). The number is derived, never stored: a reorder in the
builder renumbers everything on the next render, and a reference always matches what the page shows.
Content is `C` rather than `P` because a block may be a table, a list or a set of fields.

**A mapping has at least one entry, and `none` is a section.** Left free to answer with an empty
list, a constrained model takes it: the empty list is one cheap token, and gemma-4-26b answered
`{"assignments": []}` to notes it sorted readily when asked without a schema. So the schema sets
`minItems: 1` and adds a `none` key for material that belongs to no section. A passage assigned
there is counted as unplaced and never filed, which keeps "nothing here fits this document" a
correct answer.

**docx has two paths**, because a rule builder should not have to produce a Word template before
anyone can get a document out, and should be able to when branding matters. `render_plain` builds
a clean document directly — real heading styles, real Word tables, no setup. `render_with_template`
merges the same content into the rule builder's `.docx`, where logo, fonts and CI colours already
live. Template tags are linted against spec keys at upload, including tags in table cells and
headers, so a template naming a renamed section fails then rather than at export time. How a rule
builder gets such a template, and how it survives the type changing under it, is [§16](#16-the-docx-template).

Step 3 is the checkpoint that matters. If a 4D cannot be walked from start to finish with
hand-typed content and no model involved, something was built in the wrong order — and every later
step will be debugged through an LLM that makes everything non-deterministic.

## 15. The structured spec editor

YAML plus an honest validator is the right trade while the rule builders are the people who wrote
the spec in the first place. It stops being the right trade the moment a quality manager who has
never seen YAML is expected to define a document type. This section was written as an estimate of
what that would take; it is now a description of what it does, with the estimate's reasoning kept
because the reasoning is what the code has to keep being true to.

Routes live under `/doc-types/drafts/{id}`; the service is `services/drafts.py`, the vocabulary
`web/builder.py`, the tests `tests/test_builder.py`. The YAML editor is untouched and still there.

### 15.1 What it is, concretely

Five object types, and one of them carries the weight:

| Form | Shape | Difficulty |
|---|---|---|
| Section | key, title, description, guidance, required, `depends_on`, style | Easy |
| Question | key, prompt, type (5), required, hint, options for `choice` | Easy |
| Block | key, label, kind (5) — plus a row editor for table columns or keyvalue fields | Moderate |
| Quality criterion | id, title, kind (3), scope (document, or a set of sections), rubric or points | Moderate |
| **Requirement** | id, kind (**9**), block, severity, and a different parameter set per kind | **The bulk of the work** |

The requirement builder *is* the product. Everything else is a form over flat fields; this one is a
discriminated union whose parameters must be chosen from what exists elsewhere in the spec:

- `block` — a select over this section's blocks, never a text field.
- `fields` / `field` — a second select over *that block's* columns or fields. Two levels of
  cascade, and the second must repopulate when the first changes (an HTMX swap of the parameter
  fieldset, triggered by the kind and block selects).
- `references` for `cross_ref` — `section.block.column` chosen across the whole spec, which means
  the form needs the entire spec in scope, not just the section being edited.

The payoff is not prettiness. It is that **most linter errors become unreachable instead of
reported**: you cannot name a block that does not exist if you are choosing from a list.

**It is laid out as steps, like the document flow.** A rail lists the type, each section, the
quality criteria that span sections, and publishing. A section is worked through four phases —
*About* (heading and purpose, the rest folded under *More settings*), *Content* (its blocks),
*Questions* and *Checks* — one at a time, with the way back and on at the foot of every step. Where the builder is lives in the URL
(`focus`, `phase`), and every form carries both, so an edit lands back on the step it was made from.
The problem list is folded above every step and open on the publish step, and each problem links to
the step and row it belongs to.

**Moving on saves first.** In the document flow the way on is the step's own submit button. In the
builder a step holds several forms and the way on is a link, so the back and next links, the rail
and the phase tabs carry `data-save-first`: `static/stepsave.js` submits each form `dirty.js`
reports unsaved, one at a time, then follows the link, and stays put if a save fails or is refused.
An unsaved form is marked where it is, and the next button reads *Save and next* while there is one.

**A suggestion is held on the draft until it is kept or discarded.** `doc_type_draft.suggestions`
holds the open question and criterion suggestions per section, so leaving a step does not lose
them. It is written with `updated_at` pinned to itself: a suggestion is not an edit, and moving the
concurrency token would make every open form on the page stale.

**Content comes before questions, and proposes them.** Deciding what a section is made of comes
first; the questions are what it is written from. `propose_questions` reads the purpose, the
guidance and the blocks, and proposes questions the rule builder ticks to keep. Its prompt leaves
out what a labelled field or a table column already asks for. The schema requires at least one
question, because allowed an empty list this model returns one (§14); unticking is cheaper than
getting nothing. A question names no block: every answer reaches every block's drafting, and the
model places it. The document flow keeps its own order, questions before writing, because there
the author answers before the assistant drafts.

**Pasted material is sorted by what a section holds, not only by what it asks.** The overview the
sorting call reads lists each section's block names beside its questions, so a section without
questions is still placed by its content.

**A section's checks include its own quality criteria.** A criterion scoped to exactly one section is
shown and edited in that section's *Checks* phase, with its scope fixed. The quality step still lists
every criterion and is where ones spanning sections or the whole document are edited. The section's
questions are listed there too, each with a suggestion button: `propose_criterion` with one
`question_key` builds a criterion for whether the finished section answers that question, with the
other questions as context. A suggestion is added only when accepted, as a warning.

**Agreement between sections is offered only where more than one section is read.** `consistency`
is judged exactly like `rubric`, over whatever content the check is given, so on a block check or a
one-section criterion it could only read the place it is supposed to compare against the rest. The
builder offers it on the quality step only, as *Must not contradict the rest of the document*, prefilled with `NO_CONTRADICTION` so
it needs no text to be useful. The linter still accepts it anywhere, and a spec that already has it
elsewhere keeps it.

### 15.2 The three things that make it harder than it looks

**A draft must be allowed to be invalid.** Today `doc_types.review()` is all-or-nothing, because a
textarea is submitted whole. A structured editor is a sequence of small edits, and the intermediate
states are legitimately broken — you add a section before its blocks, a requirement before the
column it checks. So a draft is stored as **raw JSON, not a validated `DocTypeSpec`**, validation
moves from "on submit" to "continuously, per field", and the errors must be *anchored*:

> `LintError` needs a structural `path` (`("sections", 1, "requirements", 0, "block")`) beside its
> human-readable `where`. Pydantic errors already carry `loc`. This is the single highest-value
> piece of preparation and it is small — an afternoon — because it makes every later UI decision
> about *where to show an error* a lookup rather than a guess.

**Keys are identity, and a form makes renaming look like editing a label.** A section key appears in
`depends_on`, in every requirement's `block`, inside `cross_ref` strings, in docx template tags, in
harvested exemplars, and in the `section`/`block`/`answer` rows of every document. In YAML, renaming
one is visibly a refactor and the linter catches what breaks inside the spec. In a text input next
to "Title", it looks like a typo fix. So keys should be **derived from the title when an object is
created, then locked** behind an explicit *Rename* action that rewrites every reference in the spec
and warns that docx templates naming the old key will fail their next lint.

**Where the draft lives is an architectural decision, not a detail.** Two options, and they are not
equivalent:

| | Client-held draft | Server-held draft |
|---|---|---|
| Edit | Local, instant | `POST` per edit, HTML swapped back |
| Lost tab | Work lost | Work survives |
| Consistency with the app | Contradicts [§1](#why-not-a-split-frontend-and-backend) | The same bet as everything else |
| Cost | No migration | `doc_type_draft` table, lifecycle, conflict handling |

Take the server-held one. A `doc_type_draft` row (`spec` JSONB, `based_on` version, `updated_at`)
also buys resumability and, later, more than one person editing a type — and the moment two people
do, you need an optimistic `updated_at` check per edit that answers with a conflict fragment rather
than letting the last write win in silence. Design that in; retrofitting it means auditing every
edit route.

### 15.3 What a rule builder actually needs beyond forms

Filling in forms does not tell anyone whether a document type is any good. Five things do, and three
of them are nearly free because the functions already exist:

| Feature | What it gives | State |
|---|---|---|
| Live prose view of the draft | The `/doc-types/{key}/versions/{v}` read view, rendered from the draft as it is edited | **Built** — the same `doc_type.html`, rendered from the draft. A draft that does not parse says so instead |
| "This is what the assistant will be told" | `describe_requirement()` rendered live under a check as its parameters are chosen | **Built** — and it answers with nothing, rather than a sentence full of blanks, until the check is finished |
| The assembled prompt, read-only | [DESIGN §5.8](DESIGN.md#58-instructing-the-model) promised this and nothing built it | **Built** — `draft_block`'s system message was extracted into `draft_system_message()` and the route calls that, so the page cannot drift from what is sent. Only the runtime half is missing, and it does not exist until there is a document |
| A scratch document from the draft | The only real test of a type: walk it. Needs a document to pin something unpublished — cleanest as a version flagged `draft`, hidden from the creator's type list | Not built. The cheap half of it — read the type back, read the prompt — is above, and the expensive half is still a schema change |
| Diff against the version it is based on | People will not think in versions once there is autosave; show them what changed | Not built. The YAML view makes it possible by hand; a text diff against `based_on` is the honest next step |

### 15.4 Things to watch out for

These were the warnings. They are now the invariants, and each says where it is kept.

1. **No free-text prompt field. Ever.** In a form editor the temptation is overwhelming — an empty
   *Additional instructions for the assistant* textarea is one commit away, and it dissolves
   [DESIGN §5.8](DESIGN.md#58-instructing-the-model) completely. The checks are the instructions;
   the only free text a rule builder writes is a **rubric**, which is a check, and is graded. *Held
   by there being no such field, and by the prompt view saying in as many words that the way to
   change what the assistant is told is to change the checks.*
2. **Publishing must stay additive and deliberate.** Autosave belongs to drafts. If autosave ever
   creates versions, `doc_type_version` becomes a keystroke log and pinning stops meaning anything.
   *Held by `drafts.publish()` being the only path from a draft to a version, and by it deleting the
   draft rather than leaving one that could publish again.*
3. **Keep the YAML path authoritative.** The form and the YAML are two views of one model, and a
   round-trip test — form-edited draft → YAML → parse → equal — is what keeps them honest. Specs
   are meant to be git-tracked and reviewed by people; losing that to a database-only editor would
   be a real regression. *Held by that test, by the YAML view of a draft being editable in both
   directions, and by a valid draft being dumped through the model so its YAML matches the file
   `Download YAML` gives.*
4. **The requirement kinds are a closed vocabulary on purpose** ([Deliberately absent](#deliberately-absent)).
   A form editor invites "just one more kind" per request, because adding one looks like adding a
   `<select>` option. Every kind is also a check implementation, a schema, a description sentence
   and a test. *Held by `builder.CHECK_KINDS` being a translation of `spec/models.py`'s vocabulary
   rather than a second list.*
5. **`depends_on` is a graph, and a form will let someone draw a cycle.** The linter catches it; the
   UI should refuse it at the point of clicking, by offering only sections that cannot create one.
   *Held by `drafts.allowed_dependencies()`, which offers only the sections that do not already
   reach back.*
6. **Severity needs plain language.** `blocker` and `warning` mean "cannot export without writing
   down why" and "flagged, not blocking" — say that in the form, not in a tooltip. *Held by
   `builder.SEVERITIES`, where the explanation is the option text and the word never appears.*

More, learned in the building:

7. **The menu of checks is derived from what the linter would allow.** Offering a row count on a
   paragraph and then reporting it as an error is a worse editor than not offering it, so
   `builder.kinds_for()` reads the linter's constraints forwards. Keep the two in step — a kind the
   linter would reject for a block kind must not appear on the list.
8. **A form editor makes it easy to build a type that cannot work.** The first type built with the
   builder had two sections with no blocks, which the linter allowed. That spec parses and
   publishes, and then: the sections export as nothing — not even their headings, so a whole
   document came out as just its title — there is no block for the assistant to draft, so the draft
   button ran a job over nothing, and a section with no questions either can never leave `empty`,
   which `can_complete` refuses, so it was a permanent dead end. Every symptom appeared to the
   *author*, days later, and none of them named the cause. The linter now refuses a type with no
   sections and a section with no blocks, and `add_section` gives every new section a paragraph so
   the ordinary case is right without a decision. The general lesson is the one worth keeping: **in
   a YAML editor an omission looks like an omission; in a form editor it looks like a field nobody
   happened to fill in**, so anything the engine needs has to be either seeded or refused, never
   merely permitted.
9. **A derived key needs a length, and the field it derives from has to look like a name.** The same
   type had a block whose label was, character for character, the section's *description* — giving a
   151-character key, in a `varchar(100)` column. It parsed, linted, published, and then failed on
   INSERT the first time somebody started a document: a 500 in front of the author, a long way from
   the rule builder who caused it. Three changes, because one is not enough: `slug()` caps what it
   derives (`drafts.KEY_LENGTH`); the linter refuses a key the database cannot store
   (`linter.MAX_KEY`), which covers specs written as YAML or imported; and `documents.create()`
   refuses to build on a version that does not lint, because a published version is immutable and
   keeps whatever made it unusable. The field was the real cause, though: it said *"Add something to
   write…"*, which invites a description rather than a name — so it now asks for a name, shows
   examples, and carries a `maxlength`. **A field that derives an identifier has to say so.**
10. **Test the form, not just the function behind it.** Every rename had a unit test, every unit
    test passed, and not one rename in the page worked: the form posted a new name and nothing
    saying *what* to apply it to, so the route renamed `''` and answered "no key '' here". A service
    that is correct and a form that never reaches it are indistinguishable from the service's side.
    The rename tests now go through HTTP, parameterised over all five object types and the document
    type, which is the only place the wiring is visible.

### 15.5 What it cost, and what it bought

The estimate was right about the shape. Path-anchored errors and the draft table were small; the
section, question and block forms were ordinary; the requirement builder with its cascading selects
was most of it. The estimate was right about the payoff too, and it is worth stating plainly:
**most linter errors are now unreachable rather than reported.** A block that does not exist cannot
be named, a column of the wrong table cannot be chosen, a dependency cycle cannot be clicked, and a
check of a kind the block cannot satisfy is not on the menu.

What is not built is in [BACKLOG §8](BACKLOG.md).

## 16. The docx template

One template per document type, bound to a version, carried forward when the next one is published.

### 16.1 What a template references

Sections are fixed by the spec, so a template names them: `{{ d2_problem.description }}`. What
varies at runtime is inside a section — table rows, list items — and those repeat.

Each block is exposed as a `BlockValue`: a `str` subclass whose text is the flattened form, with
its structure beside it.

| Attribute | On | For |
|---|---|---|
| *(the value itself)* | every kind | `{{ d1_team.members }}` — flattened to text |
| `.rows` / `.columns` | table, keyvalue, image_ref | `{%tr for row in d1_team.members.rows %}` — a real Word table row, repeated, in the designer's table style |
| `.items` | list | `{%p for item in x.items %}` |
| `.paragraphs` / `.rich` | prose | docform `RichText`; markdown emphasis becomes Word runs |
| `.filled` | every kind | `{% if x.filled %}` — drop an empty chapter |

Also in scope: `{{ title }}`, `{{ doc_type }}`, `{{ section.title }}`, and `sections` as an ordered
list for a template that would rather loop than name each one.

Prose is markdown ([DESIGN §9](DESIGN.md#9-markdown-integrity)), parsed by `markdown-it-py` and
walked into RichText runs — `{{ }}` alone would print the asterisks.

### 16.2 The starter template

`render.docx.starter(spec, base=…)` generates the template from the spec: every section as a Word
heading, every block as a correctly spelled tag, tables and lists already wrapped in their repeat
loops. The rule builder downloads it, brands it in Word, and uploads it back — they never type a
section key, so most lint errors are unreachable rather than reported.

`base` is the house style: a company `.docx` holding header, footer, logo, fonts and colours, and no
content. The starter is built onto it, so branding is set once per installation rather than
reapplied to every template. `render_plain` uses it too — a document type with no template of its
own still exports onto company paper. The body of the base file is emptied before content is
appended; only its header, footer, styles and section properties are kept.

#### The house style

It is the one template bound to nothing, so it is set for the installation rather than in the
factory: step 5 of the setup page. An upload goes into the templates bucket under `house/`, and a
`house_style` row records it; the newest row is in force.
`templates.house_style(session)` resolves the upload first, then `LCF_DOCX_BASE_TEMPLATE`, then
nothing — the path stays supported for an installation that bakes its branding into an image.

Three rows are kept. That is not for reproducibility, which is already covered by exports being
stored as bytes; it is so the previous couple can be downloaded and compared, and so that replacing
the wrong file is one click to undo. Pruning drops rows, not objects: the `Backend` protocol has no
delete, and an orphaned `.docx` is cheaper than the operation that would remove it.

`review_house` is deliberately not the template linter. There are no tags to check in a file that
holds no content, so it reports what will be inherited — header, footer, an embedded image — and
warns about the predictable mistake, which is uploading a filled-in report and expecting its text to
survive. Styles are not counted as evidence of a design: every `.docx` carries around 164 of them
whether anyone touched one or not.

A test asserts over every example spec that a generated starter lints clean *and* complete against
the spec it came from.

### 16.3 Linting

`render.docx.lint(spec, template)` returns two lists, at two severities:

| | Meaning | Outcome |
|---|---|---|
| `problems` | A tag names a section, block or attribute this version does not have | Refused at upload — it would render as nothing |
| `missing` | The spec has a section or block the template never mentions | Allowed, and reported — omitting an internal section is legitimate |

It reads tags in paragraphs, table cells, headers and footers. Loop variables are collected from
statement tags first, so `{{ row.name }}` inside `{%tr for row in … %}` is not read as a section
reference. Attributes are checked against the block kind: `.rows` on a prose block is an error that
names what was probably meant.

The card on the doc type page re-lints the attached template on every render, because what
invalidates a template — a new version with a new section — happens in the spec editor.

### 16.4 Storage and lifecycle

`doc_type_version.template_uri` and `.template_filename`; bytes in the `lcf-templates` bucket, keyed
by version and timestamp so an upload never overwrites an object an earlier version points at.
`services/templates.py` holds `starter_for`, `review`, `attach`, `remove`, `fetch` and
`for_document`; `exports.render` resolves the template from the document's pinned version.

A version's spec is immutable; its template is not. Documents pin a version so the rules cannot
move under them, while [DESIGN §4](DESIGN.md#4-three-artifacts-kept-apart) requires an approved
document be re-renderable under new branding. `doc_types.publish` copies the template reference
from the most recent version that has one.

Routes:

```
GET   /doc-types/{key}/versions/{v}/template/starter   generated, onto the house style
GET   /doc-types/{key}/versions/{v}/template           what is attached
POST  /doc-types/{key}/versions/{v}/template           upload; lints, refuses on problems
POST  /doc-types/{key}/versions/{v}/template/remove    fall back to render_plain
GET   /doc-types/{key}/versions/{v}/template/card      the card, lazily loaded

POST  /setup/house-style                               upload the installation's branding
POST  /setup/house-style/remove                        undo, promoting the previous upload
GET   /setup/house-style/{id}                          read one back, to compare
GET   /setup/house-style/card                          the step's body
```

Attaching a template requires object storage: unlike an export, it is the only copy, so a missing
store raises rather than degrading.

### 16.5 Limits

`image_ref` blocks render captions as text in both paths — placing real images waits on upload and
captioning ([BACKLOG §1](BACKLOG.md)). A template is the document type's, not the document's.

## 17. The evidence desk

The fourth area of the application, and the only part that reads files. Described in full in
[EVIDENCE-DESK.md](EVIDENCE-DESK.md); what belongs here is how it sits in the rest of the system.

### 17.1 What it is for

A quality complaint arrives as a flood — the customer's form, a measurement report, photographs, a
mail thread four forwards deep — and before anybody writes a 4D, somebody has to find six numbers in
it. Intake takes a paste and assumes it fits one prompt ([DESIGN §6.1](DESIGN.md#61-intake)), which
is the right gesture for a handful of notes and the wrong one for a corpus.

The desk is three moves: **gather** the pile, **formulate** what has to come out of it, **find**
candidates a person accepts. The middle move is the one that compounds — the questions and the
patterns that answer them are saved as a *question set*, so the second complaint from the same
customer starts pre-wired.

### 17.2 How it attaches

Deliberately loosely. Its own tables, its own two service modules, its own area in the app bar, and
**no foreign key to `document`**. Two reasons, both load-bearing:

- It is useful on its own. Pulling six numbers out of a document flood is worth doing even if
  nothing is written afterwards, and a feature that only pays off once a second feature exists is
  one that gets abandoned halfway.
- Wiring extraction commands into a document type's questions means a type author can make every
  document in the organisation spend forty model calls. That seam is named in
  [EVIDENCE-DESK §11](EVIDENCE-DESK.md#11-the-seam-to-the-rest-of-the-app) and deliberately not
  built; today the bridge is an export, and the Markdown form pastes into a document's intake box
  with its quotes intact.

What it *shares* is everything structural: `services/` as the contract, the `job` table for slow
work, `storage/` for bytes, `llm/provider.py` for calls, and `llm/quoting.py` for the rule that a
model may only point at words a person supplied.

Jobs carry a document id, and a case is not a document — so the desk's jobs put the case id in
`job.scope` with a null `document_id`. That needed no schema change and keeps one job table, one
progress card and one event log for the whole application.

### 17.3 The three things it adds to the engine's grain

Each is the same bias the rest of the application already has, applied to a new problem.

**Deterministic first, and it runs to completion.** A complaint number has a shape, so a regular
expression finds it exactly and the result is testable without a model — the same reasoning that
splits `Requirement` into two species ([DESIGN §5.4](DESIGN.md#54-requirements--two-species)). The
pattern tier runs before any call is made, so a run that cannot reach the assistant still produces
every exact hit rather than nothing.

**A model's output is verified before it is data.** A proposed regular expression must `fullmatch`
every example it was built from, must not match the empty string, and must finish inside a timeout on
real material. A proposed keyword list is confirmed by a person ticking it. A quoted answer is
checked against the passage it was drawn from by the function the judged checks already use. This is
what makes asking a model to write *code* the right move in the one place the desk does it.

**Certainties and guesses are never ranked together.** A pattern hit, a keyword-narrowed answer and
an answer read out of a passage are three different kinds of claim, so candidates are grouped by tier
under headings that say so, and a pattern hit shows no confidence number at all — printing `1.00`
beside a regex match would invite the reading that the other numbers are on the same scale
([EVIDENCE-DESK §6.6](EVIDENCE-DESK.md#66-score-and-the-question-the-backlog-left-open)).

### 17.4 A run shows its work

Six candidates out of 48 passages is either a precise instrument or a broken one, and the difference
is invisible unless the run says which. So a run is a row — `evidence_run`, with per-stage counts —
for the same reason a model call is one: *why did it say that* has to be answerable weeks later.

The counts that matter most are the ones for what was **dropped**: a quote that was not in its
passage, a value the question's type could not hold, a duplicate merged. A question returning nothing
because all four of its candidates failed a date format is a fixable authoring problem; a question
returning nothing because the material is silent is not. Without those counts the two look identical,
and the person concludes the tool does not work.

A test asserts the funnel reconciles — every passage asked about is accounted for as found or dropped
with a reason — because a funnel whose numbers do not add up is how a silently-dropped candidate
presents itself.

## 18. Authentication and roles

Authentication supports three methods — **local accounts** (`scrypt` password hashes in `app_user`),
**Active Directory / LDAPS** (`ldap3` over verified TLS, direct `memberOf` groups), and **OpenID
Connect (OIDC)** (Authorization Code + PKCE via `httpx2`, ID token issuer/audience/expiry/nonce
checks + userinfo lookup, HttpOnly state cookie against login CSRF).

### First login and in-app configuration

On a freshly migrated installation (zero rows in `app_user`), every route outside `/setup` diverts
to `/setup#step-admin` to create the initial local administrator account. Creating that account
immediately signs the browser in and locks down the installation: `/setup` and `/admin` now require
an administrator session, and every other route requires a signed-in user.

From `/admin/auth`, an administrator can switch between Local, LDAPS, and OIDC, edit all provider
settings, and run two levels of live verification against **unsaved** form values before saving:

- **Quick test** (`POST /admin/auth/check`): verifies settings validity, TLS/LDAPS reachability and
  optional lookup account/Base DN/role groups (for LDAPS), or discovery document and client
  credentials (for OIDC).
- **Test user sign-in**: binds and resolves a real AD user (`POST /admin/auth/test-ldap`) or opens an
  isolated OIDC popup flow (`POST /admin/auth/test-oidc` → `/auth/oidc/callback` →
  `/admin/auth/oidc-test`) showing the exact user identity, groups, and LCF roles without replacing
  the admin's own session.

Non-secret directory settings live in `app_setting` (`key="directory"`), overlaying environment
defaults. Secrets (`LCF_LDAP_SEARCH_BIND_PASSWORD`, `LCF_OIDC_CLIENT_SECRET`) are written to `.env`
(`0600`) when entered in the UI (unless shadowed by process environment variables) and never stored
in the database or echoed back to the browser.

### Roles and attribution

| Role | Access |
|---|---|
| **Administrator** | Everything, including `/admin`, `/admin/auth`, and `/setup` |
| **Rule builder** | Doc flow, Evidence desk, and creating/editing/publishing in Doctype factory (`/doc-types`) |
| **Document creator** | Doc flow, Evidence desk, and read-only access to published document types |

For LDAPS and OIDC users, roles refresh on every sign-in from the configured `admin_group` and
optional `rule_builder_group` (leaving `rule_builder_group` empty lets every signed-in directory
user author document types). Sessions are opaque `lcf_…` tokens stored only as SHA-256 hashes in
`user_session`, failed password logins are rate-limited from the `event` log, revisions and proposal
decisions record the signed-in user's username as `actor`/`decided_by`, and `lcf add-user` /
`lcf reset-password` provide CLI recovery.
