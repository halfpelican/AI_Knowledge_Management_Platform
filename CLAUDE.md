# CLAUDE.md — Project 8, Organisational Knowledge Management Platform

Read this before touching anything. It is the single source of truth for how this
repository is built. Where this file and a chat instruction disagree, say so rather
than silently following one.

---

## 1. What this is

A VU IT Capstone (NIT3003 / NIT3004) build: an AI-powered organisational knowledge
management platform. Documents and meeting transcripts are ingested, chunked,
embedded and indexed; users ask questions in natural language; the system answers
**only** from retrieved passages the asking user is permitted to see, with every
statement carrying a verified citation.

The full specification is `Project_8-proposal_complete_V4.5.docx` in the Claude
project. Functional requirements are referenced throughout this repo by ID
(FR-01 … FR-20). Never invent a requirement. If a behaviour is not in the proposal,
raise it rather than building it.

**Team.** Benjamin Morovan (BM, lead — AI & RAG pipeline, extraction, indexing,
front-end build, database, auth & RBAC, retrieval scoping, security, NFR
verification) · Sagarika Dey (SD — REST API layer, meeting intelligence,
assistant, documentation).

### Companion documents

| File | What it settles |
|---|---|
| `M6-BUILD-PROMPT.md` | The Stage 5 brief. Earlier stages' briefs are in its git history |
| `docs/api-contract.md` | Every route and response shape. The front end builds against it |
| `docs/stage-4-open-items.md` | What Stage 4 left open, each item naming the record that holds it |
| `docs/schema-v1.md` | Table definitions, deferred tables, fixed vocabularies, schema gaps |
| `docs/ai-provider.md` | The `AIService` contract, FLM configuration, structured-output strategy |
| `docs/decisions.md` | Every settled decision, numbered, with rationale and date |

---

## 2. The M6 gate

> **Amended 22 November 2026 (D-142).** This section was headed "The only deadline that
> matters right now". M6 has passed, so the section is now the record of the gate and of
> the twelve it was built to. The next date is M8, the final deployment, on 25 November
> 2026, the last day of the unit (D-114's dated note of 23 November 2026; until then this
> note said 27 November). The section's two instructions, to build to the table and to
> cut depth before a requirement, were M6's rule and are kept as written.

**M6 — Sunday 1 November 2026 — mandatory gate.** All **twelve** MUST-HAVE
requirements demonstrable end-to-end on a deployed alpha build.

| | | |
|---|---|---|
| FR-01 | User registration | Auth |
| FR-02 | User login | Auth |
| FR-04 | Logout & session management | Auth |
| FR-05 | Role management | Auth |
| FR-06 | RBAC enforcement, server-side on every protected route | Auth |
| FR-08 | Document upload, extraction & indexing | Ingestion |
| FR-09 | Meeting transcript ingestion | Ingestion |
| FR-11 | Permission-aware retrieval scoping | Retrieval |
| FR-12 | Knowledge search & answer generation | Retrieval |
| FR-13 | Conversational knowledge assistant | Retrieval |
| FR-14 | Dashboard overview | Presentation |
| FR-15 | Document repository & filtered browsing | Presentation |

**Not in the gate.** FR-03 and FR-10 (SHOULD) and FR-16 sit in NIT3004, and are built
(D-130, D-104, D-125).
FR-07, FR-17, FR-18, FR-19, FR-20 (COULD) were protective: they would have been dropped in that
order had the schedule slipped, and dropping them did not move the M6 number. FR-19 and
FR-20 have since been built (D-107, D-132, D-138).

Older documents say "fourteen MUST-HAVE (FR-01 to FR-14)". That range is wrong: it
excludes FR-15, which is MUST, and includes FR-03, FR-07 and FR-10, which are not.
The corrected list is the table above. Build to the table.

**Breadth beats depth at this gate.** Twelve requirements working simply scores
better than eight working well. When you are behind, cut depth inside a
requirement — fewer filter dimensions on FR-15, a leaner FR-14 dashboard — never
cut a requirement.

---

## 3. Stack

| Layer | Choice |
|---|---|
| Backend | Django 5.x + Django REST Framework |
| Database | PostgreSQL 16 + pgvector (via the `pgvector` package's `pgvector.django` module) |
| Frontend | React + Vite |
| Generation & embeddings | **Claude Haiku 5.5 + Voyage `voyage-4`**, the `anthropic` provider, the default since D-122; **FastFlowLM (FLM)** on the AMD Ryzen AI NPU as the offline alternative — see §4 |
| Extraction | `pypdf`, `python-docx`, `openpyxl`; TXT read directly |
| Tests | `pytest-django`; Vitest + Testing Library + jsdom for `frontend/` (D-62) |
| Python | **3.12** — matches the CI runner. Pinned in `.python-version` and CI. |

> **Corrected 22 November 2026 (D-142).** Four statements in this file had been wrong and
> are corrected in place. This table named `pgvector-django`, a package the project has
> never depended on. Section 4 called the `openai` package the client for both providers,
> and listed `embed` and `generate_statements` without their keyword arguments. Section 5
> said the tuned constants live in `apps/core/constants.py` and nowhere else, with no
> mention of the lockout values `.env` may tighten or of the front end's copies.

One database serves both the relational schema and the vectors, so a record and its
embedding are written in the same ACID transaction (NFR-21).

---

## 4. AI provider — the most important rule in this file

**No application code may import an AI vendor SDK directly.** Every AI call goes
through `apps/ai/base.py`, which exposes exactly the operations listed here:

```python
class AIService(Protocol):
    def embed(self, texts: list[str], *, input_type: InputType | None = None) -> EmbeddingResult: ...
    def generate_statements(self, question: str, passages: list[Passage], *,
                            on_attempt: Callable[[GenerationAttempt], None] | None = None) -> StatementList: ...
    def health(self) -> ProviderHealth: ...
    def classify_document(self, title: str, text: str, scheme: TagScheme) -> DocumentClassification: ...
    def transcribe(self, audio: bytes, *, filename: str = "segment.wav") -> Transcription: ...
    def transcription_health(self) -> ProviderHealth: ...
    def summarise_meeting(self, title: str, passages: list[str]) -> MeetingSummaryDraft: ...
```

The list, not a count, is the source of truth. Two keyword arguments are part of it: `embed`'s
`input_type`, which says whether the texts are questions or passages (D-116), and
`generate_statements`' `on_attempt`, an observer that changes nothing the model is asked
(`docs/ai-provider.md` section 1). `classify_document` arrived with FR-10 on 9 November
2026 (D-104). `transcribe` and `transcription_health` arrived on 10 November 2026 with recording
transcription (D-123): only FLM has speech-to-text, so the FLM and Anthropic providers alike send a
segment to FLM's Whisper, selected by its own `TRANSCRIPTION_PROVIDER` (`none` by default), not by
`AI_PROVIDER`. `summarise_meeting` arrived on 11 November 2026 with FR-16 (D-125): one
structured call returning a meeting's summary and action items, on whichever provider
`AI_PROVIDER` names.

Two implementations, selected by the `AI_PROVIDER` environment variable:

- `anthropic` — Claude + Voyage, the proposal's §9.2 production configuration.
  **The default since 10 November 2026 (D-122),** after every tuned value was
  re-derived on it, each per model: the relevance threshold and partial-match floor
  (D-120), FR-19's grouping threshold and FR-10's confidence threshold (D-122).
  Generation and classification run on Claude Haiku 5.5 (D-121), embeddings on Voyage
  `voyage-4` at 1024. **Funded since 10 November 2026** by the Max plan's monthly Claude
  API credits (D-113, superseding D-35's "no budget"); Voyage is billed separately. It
  needs no NPU, so M8 can be hosted on any device with the platform in place (D-114).
  Keys live in `.env` only.
- `flm` — FastFlowLM, local, on the NPU. Free, offline, no key. **The default until
  10 November 2026:** the M6 alpha and every measurement up to then ran on it. Now the
  offline alternative.

Which provider is the default, and which one M8 runs on, are decided by measurement.
The provider is chosen once, at setup: `AI_PROVIDER` in `.env` before the first
`migrate`. A database keeps the provider it was set up with (D-131). Changing provider
means a new database, set up under the new provider and ingested again, with every
tuned value re-derived on the new vectors before it is relied on.

If you find yourself writing `import anthropic` or `from openai import OpenAI`
anywhere outside `apps/ai/`, stop — that is the bug.

Full contract in `docs/ai-provider.md`.

### FLM configuration (the offline alternative)

Development runs on **native Windows with PowerShell** — not WSL. The NPU is not
visible from inside WSL2, so keeping everything on the Windows side means
`127.0.0.1` genuinely is the same machine and there is no host-IP indirection. With
the `anthropic` default nothing needs the NPU, but the scripts and runbooks still
assume this setup. Running FLM also needs a database set up under FLM.

```powershell
# In its own PowerShell window, left running
flm serve gemma3:4b --embed 1
```

**FLM must serve on port 8625.** Its own default is 52625, so set the `FLM_SERVE_PORT`
environment variable to 8625, or pass `--port 8625`, and check with `flm port` (D-142).

**FLM must be v0.9.39** (D-83). From v1.0.4 onward its embeddings are non-deterministic
(upstream ROCm/FastFlowLM#732): the same text embeds to a different vector each time, so
retrieval silently returns noise while chat still works. Check with `flm version`, and run
`scripts/check_flm.py` before any measurement, load test or demonstration; it fails on a
noisy build. Newer releases are evaluated after M8, and a version whose vectors differ means a
full re-index.

```
AI_PROVIDER=flm
FLM_BASE_URL=http://127.0.0.1:8625/v1
FLM_API_KEY=flm                          # placeholder, no real credential
FLM_CHAT_MODEL=gemma3:4b
FLM_EMBED_MODEL=embed-gemma
```

FLM speaks the OpenAI wire format, so the `openai` Python package is its client, and Voyage's
embeddings go through the same package: only `base_url`, `api_key`, the model names and
Voyage's `input_type` (D-116) differ. Claude is called through the `anthropic` package.

### Embedding consistency (FR-08 — this will bite you)

Vectors from different models are not comparable but still return a plausible
similarity score, so a model change is a silent corruption, not an error. Therefore:

- Every `ContentChunk` row stores `embedding_model` and `embedding_dimension`.
- Retrieval executes **only** over chunks whose recorded model matches the current
  query model. Mismatched chunks are excluded, not ranked.
- The pgvector column dimension comes from `EMBEDDING_DIMENSION`, never a literal.
- A database keeps its provider (D-131). The startup check refuses a database set up
  for another provider. `reindex --provider <name>` rebuilds chunks with the database's
  own provider only.

This is risk R10 in the register. It is the highest-scoring technical risk and the
one most likely to be discovered the night before the demo.

---

## 5. Tuned constants

These live in `apps/core/constants.py` and nowhere else on the server, with one exception
since D-130: `.env` may tighten the two lockout values, never loosen them. The front end
restates some of them in `frontend/src/constants.js`, and
`apps/api/tests/test_front_end_constants_agreement.py` fails when a copy drifts. Values
marked *tune* are set during evaluation, not guessed in a code review.

| Constant | Value |
|---|---|
| `CHUNK_SIZE` | 500 tokens |
| `CHUNK_OVERLAP` | 50 tokens |
| `TOP_K` | 25 initially, *tune* |
| `RELEVANCE_THRESHOLD` | **0.30** — cosine similarity floor for admitting a passage. Kept after step 7 tested higher and lower values (D-102). Per embedding model since D-120: **0.2687** for `voyage-4` (`RELEVANCE_THRESHOLD_BY_MODEL`); 0.30 for EmbeddingGemma and any model not listed |
| `PARTIAL_MATCH_FLOOR` | **0.0**, i.e. no floor — a near miss is offered as a partial match only at or above this; D-56 stays open (D-102). Per embedding model since D-120: **0.2468** for `voyage-4` (`PARTIAL_MATCH_FLOOR_BY_MODEL`) |
| `MAXIMUM_CONTEXT_TOKENS` | *tune* — ceiling on grounding context per call |
| `MAXIMUM_GENERATION_ATTEMPTS` | **3** — 1 initial call + 2 retries, then 503 (NFR-19) |
| `MAXIMUM_EMBED_ATTEMPTS` | **3** — 1 initial call + 2 retries, then flag the item |
| `MAXIMUM_CLASSIFY_ATTEMPTS` | **3** — 1 initial call + 2 retries (FR-10, NIT3004). Since D-139 each request of a classification has the three: every section's, and the final one |
| `MAXIMUM_KEY_POINTS` | **5** — the most key points one classification reply may give (FR-10, D-139) |
| `MAXIMUM_SUMMARY_CHARACTERS` / `MAXIMUM_KEY_POINT_CHARACTERS` | 600 / 200 — the longest summary and the longest key point a reply may give; a longer one is a schema violation, retried and never trimmed (D-139) |
| `MAXIMUM_SUMMARY_SECTIONS` | **8**, *tune* — sections of a document longer than `CLASSIFICATION_INPUT_TOKENS` that are summarised before the final request; past it the summary covers only those sections, and the record and the page say so (FR-10, D-139) |
| `CLASSIFICATION_INPUT_CHARACTERS` | 15,000 — the most characters of document text one classification request carries, for the opening and for a section alike: ten characters a token, FR-16's ratio, which the project's own documents never reach (their longest section is 9,780). A text it cuts is recorded as cut (D-139, the closing security review's S1) |
| `MAXIMUM_TRANSCRIBE_ATTEMPTS` | **3** — 1 initial call + 2 retries (recording transcription, D-123) |
| `MAXIMUM_SUMMARY_ATTEMPTS` | **3** — 1 initial call + 2 retries (FR-16, D-125) |
| `MAXIMUM_MALFORMED_SUMMARY_REPLIES` | **2** — 1 malformed reply + 1 retry, within the three (FR-16: "a malformed response triggers one retry") |
| `MINIMUM_SUMMARY_TRANSCRIPT_LENGTH` | 200 tokens, *tune* — below this a transcript is not summarised and the summary routes answer 422 |
| `SUMMARY_INPUT_TOKENS` / `SUMMARY_INPUT_CHARACTERS` | 10,000 tokens, *tune* — the most of a transcript one summary request carries, as whole passages / 100,000 characters, the same cap in characters, which real speech (5.7–6.3 characters a word) never reaches (D-125's third note) |
| `MAXIMUM_SUMMARY_RETRY_RUNS` / `SUMMARY_STALE_AFTER_SECONDS` | 3 queued runs, then a failed summary leaves NFR-20's retry queue / 2,400 s, after which a run still Processing is an orphan |
| `MAXIMUM_MALFORMED_RETRY_RUNS` | 1 — a run that failed because no reply conformed is queued once, not three times (D-125's third note) |
| `MAXIMUM_ACTION_ITEMS_PER_MEETING` | 200 — a person's addition past it is refused with 409 (D-125's third note) |
| `MAXIMUM_SUMMARIES_IN_FLIGHT` / `MAXIMUM_SUMMARIES_WAITING` | 2 — background summary runs calling the provider at once in one server process / 20 waiting for a place, past which a run is queued as "busy" for the hourly retry (D-125's third note) |
| `TRANSCRIPTION_SEGMENT_SECONDS` / `MAXIMUM_TRANSCRIPTION_SEGMENT_SECONDS` | 30 s, the page's segment / 60 s, the most the server transcribes in one request |
| `TRANSCRIPTION_SILENCE_DBFS` | **-45 dBFS**, *tune* — a segment whose loudest half second is quieter is never sent to Whisper |
| `MAXIMUM_RECORDING_BYTES` | 500 MB — the largest recording the page decodes; client-only, since the recording never reaches the server |
| `MAXIMUM_TRANSCRIPTIONS_IN_FLIGHT` | 2 — segments the whole server sends to FLM at once (D-123) |
| `MAXIMUM_TRAVERSAL_DEPTH` | **2**, *tune* — hops the knowledge map walks from a selected node (FR-20): the shortest walk that joins one item to another through a tag or a person they share (D-132) |
| `MAXIMUM_NODE_COUNT` | **50**, *tune* — nodes one knowledge-map response returns before truncation is reported (FR-20): the smallest multiple of 50 that holds the reference corpus's whole map, 41 nodes (D-132) |
| `MAXIMUM_STATEMENTS` | **6**, *tune* — chosen on the development set; a retry after a cut-off asks for fewer (D-100) |
| `MINIMUM_QUESTION_LENGTH` | ~10 characters |
| `MAXIMUM_QUESTION_LENGTH` | ~500 characters |
| `MINIMUM_CONTENT_LENGTH` | below this, mark "insufficient content", do not embed |
| `MAX_UPLOAD_BYTES` | 50 MB |
| `ACCEPTED_FORMATS` | **PDF, DOCX, XLSX, TXT** — four, per D-15 |
| `LOCKOUT_THRESHOLD` / `LOCKOUT_DURATION` | 5 attempts / 15 minutes (FR-02 enforces, D-25; FR-03 adds the interface, NIT3004). `.env` may tighten either, never loosen it (`LOCKOUT_THRESHOLD`, `LOCKOUT_DURATION_MINUTES`, D-130) |
| `NO_ANSWER_MESSAGE` | fixed text, defined once |

**The attempt constants are totals, not retry counts.** The proposal words them
as "2 retries", which is the same thing said differently. Comment each one
`# 1 initial call + 2 retries` so nobody helpfully corrects them to 2. NFR-19's
fault-injection test asserts the provider was called exactly three times before the
503 — that test is what keeps this honest.

`ACCEPTED_FORMATS` is four formats, not the six named in FR-08's upload area. DOC and
XLS are legacy binary formats with no parser in the stack, and accepting a format
that always returns 415 is a defect rather than a feature. The client-side rejection
message names the same four. See D-15.

Fixed vocabularies — document and meeting status values, classification dimensions,
source types, no-answer reasons — are in `docs/schema-v1.md` §3 and live in the same
constants module.

---

## 6. Invariants — breaking one of these fails the project, not just a test

1. **Permission filtering happens before ranking, never after.** FR-11 restricts the
   candidate set at retrieval. Material outside the user's scope must never reach
   the AI service, must never contribute to an answer, and its existence must not be
   disclosed — not by a result count, a total, or an error message that distinguishes
   "not found" from "not permitted". Filtering a ranked list afterwards is the wrong
   shape and will be caught in the demo.
2. **`visible_to_roles` is denormalised onto `ContentChunks`**, stamped at ingestion
   from the owning Document or Meeting, so invariant 1 is a predicate on the same
   table as the vector rather than a discipline someone has to remember. No query
   shape can rank first. Changing a source's visibility **re-stamps every one of its
   chunks in the same transaction** — that cascade is a model-level guarantee, not a
   convention, and it has its own test. See D-17 and D-47.

   > **This invariant asserted something untrue from 12 September to 25 September
   > 2026, and the correction is dated rather than quietly applied.** The cascade was
   > written here as a model-level guarantee with its own test; it was neither. There
   > was no `save()` override, no signal, and no test. It was found by the FR-11
   > scoping work at Stage 4 item 11, after the clause enumeration, and implemented
   > the same day as item 11a. The measured consequence was invariant 1 broken with
   > evidence: narrow a document to `[Administrator]`, and `GET /api/documents`
   > correctly returned `[]` while `POST /api/ask` still answered an Employee with a
   > citation from that document. It was latent only in the sense that no shipped
   > route mutated the column — the corpus loads by script and `README.md` documents
   > a `manage.py shell` snippet for direct row edits, which is how it would have
   > been reached in practice. The lesson is about this file: an invariant that
   > describes its own enforcement is a claim, and a claim in a document nobody tests
   > is indistinguishable from an intention. Nine of the other ten were audited as
   > claims at the same time; `docs/stage-4-clause-audit.md` records what that
   > found.

   > **Qualified 30 November 2026 (D-144).** The guarantee covers writes made through
   > the model:
   >
   > - `save()`, however its arguments are given;
   > - `update()`, `bulk_update()`, an upsert through `bulk_create(update_conflicts=True)`
   >   and `abulk_create`, through `objects` or a related manager;
   > - `update_or_create()`.
   >
   > The upsert was a known hole, pinned by a test, from 25 September until D-144
   > closed it. Five routes still write a source's `visible_to_roles` without
   > re-stamping its chunks: `_base_manager`, a queryset built by hand, `loaddata`'s
   > raw save, a direct `save_base()` call, and a historical model in a `RunPython`
   > data migration. A direct write to a chunk's stamp, and raw SQL, are outside the
   > cascade by design. Nothing in the repository uses any of these on a source.
   > `apps/core/visibility.py` and D-144 name each one, and on 30 November 2026
   > Benjamin chose to leave them named rather than closed.
3. **Meetings are scoped by role, never by attendance.** `Meetings.visible_to_roles`
   mirrors `Documents` exactly. Knowledge has to outlive the people who were in the
   room, and a second scoping mechanism would mean two code paths through the single
   filter that matters most. `MeetingAttendees` is a participation record for FR-20,
   not an access control. See D-16.
4. **Authorisation is server-side, always.** Hiding a UI element is usability, not
   security. Every protected route checks the role on the server. 401 for an invalid
   or expired token, 403 for a role lacking the permission. DRF defaults to
   `AllowAny`, so `DEFAULT_PERMISSION_CLASSES` is set to `IsAuthenticated` before the
   first protected route exists — until that line lands, FR-06 is not partly done, it
   is inverted.
5. **Citation verification is application code, not a model judgement.**
   `verifyCitations()` receives passage *identifiers* and checks set membership
   against the IDs supplied in the prompt. Any statement whose identifier is absent,
   unrecognised or fabricated is removed before the answer is returned. It cannot
   and does not assess whether a passage actually supports the statement — that
   limitation is known, conceded, and must not be papered over with a second model
   call.
6. **There is no interface state that shows an uncited factual statement.** If
   nothing survives verification, the no-answer response is returned — not a
   fragment, not greyed-out text, not a "withheld" panel.
7. **No-answer has two distinct paths, logged separately.** (a) No passage exceeded
   `RELEVANCE_THRESHOLD` — return without invoking generation at all. (b) Passages
   retrieved but no statement survived verification. A rising rate of (b) means
   retrieval is admitting passages that do not answer the question. The distinction
   lives in `QueryLog.no_answer_reason`.
8. **A failed AI step never discards the source.** Transcript storage, document
   storage and indexing status are independent of summarisation or classification
   success (NFR-20).
9. **Ingestion is atomic.** A document record and its chunks and vectors commit
   together or not at all (NFR-21). No orphaned or half-indexed rows.
10. **Structured output or nothing.** A generation response that does not conform to
    `STATEMENT_LIST_SCHEMA` is treated as no response and retried, then 503.

---

## 7. Git discipline

**Commit at every stage increment.** Not at the end of a session, not when a feature
is "finished" — at each numbered step in the build plan. A stage that ends without a
commit did not happen.

- Branch per requirement: `feat/FR-08-document-ingestion`. Work that spans
  requirements branches by its primary one (`fix/FR-12-citation-cascade`); a
  stage- or item-numbered branch breaks this rule (D-61's gap 14).
- Conventional commits, FR ID in the subject:
  `feat(FR-08): extract text from PDF, DOCX, XLSX and TXT`
- Never commit `.env`, an API key, or a database dump.
- Tests for a requirement land in the same commit as the requirement.
- `main` stays runnable. If either suite fails on `main` — `pytest`, or `npm test`
  in `frontend/` — that is the only priority.
- Each stage merges to `main` by pull request before the next begins. A branch that
  CI has only ever seen in isolation has not been integrated, and teammates need a
  real base to branch from.

### Migrations

These rules apply to **every** agent that writes a migration, not only
`django-backend`.

- Migrations are additive and reversible.
- Never edit a **pushed** migration's operations — add a new one.
- The one exception is a missing `dependencies` entry, which no later migration can
  supply, since dependencies are a property of the node rather than an operation.
  Correct it in place, only while no other environment has applied it, and log the
  edit in `docs/decisions.md` with that evidence.
- `python manage.py makemigrations --check --dry-run` runs in CI. Models and
  migrations agreeing is a permanent condition, not a one-off check.

---

## 8. Definition of done

A requirement is done when **all** of these hold — not four of five:

1. The endpoint or component behaves as its FR section specifies, including the
   error paths and the stated HTTP status codes.
2. **Both suites pass: `pytest`, and the front-end suite (`npm test` in
   `frontend/`).** The server side is tested from **both** an Employee and an
   Administrator session (Objective 01 requires 100% of protected endpoints
   covered from both roles). A clause that only the interface can satisfy — what
   a screen shows, withholds or offers — is tested in the front-end suite. An API
   test does not stand in for it, and neither does hand-testing.

   > **Amended 28 September 2026 (D-62).** This condition used to read "`pytest`
   > passes", and that wording is why the front end had no automated evidence from
   > Stage 2 until Stage 5 item 4. A front-end test could not satisfy it, and the
   > condition could not require one, so this file's definition of done left out a
   > whole layer. D-25 raised the gap and it stayed open.
3. The happy path and at least one failure path are both tested.
4. The work is committed on its branch with the FR ID in the message.
5. `requirements-auditor` has checked it against the FR text and reported no gaps.

---

## 9. How to work here

- Six subagents live in `.claude/agents/`. Use them — each is scoped to a slice of
  the system and carries the invariants for that slice. Rules that apply to more than
  one agent live in this file, not in an agent file, so that every agent sees them.
- Follow `M6-BUILD-PROMPT.md` stage by stage. Do not skip ahead; the ordering is the
  critical path, and authentication genuinely gates retrieval scoping.
- When a decision is not settled, stop and ask rather than picking silently. Settled
  decisions are numbered in `docs/decisions.md`; cite the number in code comments and
  commit messages rather than restating the rationale.
- Report what is actually true. An overstated summary is worse than a blocker,
  because the auditor reads the repository rather than the summary and the
  discrepancy surfaces later and more expensively.
- Prefer the boring implementation. This is a capstone with a fixed gate, not a
  product. Cleverness that costs a day is a bad trade.
