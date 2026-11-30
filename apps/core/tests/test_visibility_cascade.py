"""The invariant-2 cascade at the model level: the test CLAUDE.md says it has.

    Changing a source's visibility **re-stamps every one of its chunks in the same
    transaction** — that cascade is a model-level guarantee, not a convention, and it has
    its own test. See D-17.

This is that test, and the "model-level" half is what it is built to establish rather than
assume. Nothing here goes through a view, a serializer or a URL: the cascade is exercised by
``document.save()`` and by ``Document.objects.filter(...).update(...)``, because a guarantee
that only holds when a particular endpoint remembers to call something is the convention
invariant 2 refuses. ``apps/api/tests/test_fr11_scoping.py`` section 8 carries the
consequence at the boundary — the same change, then ``POST /api/ask`` — and the two are
deliberately separate: the boundary test would still pass if a view did the re-stamping, and
these would not.

**Both source models, the same mixin.** Documents and Meetings mirror each other exactly by
D-16, so every property below is asserted for both, parametrised over the two rather than
written twice, and a divergence between them fails here instead of appearing as a meeting
that is answerable after being restricted.

**Widening as much as narrowing.** Narrowing is the security direction; widening is the one
that gets found later, when a document restricted by mistake stays unanswerable after the
mistake is corrected and the only visible fix is a re-index of material whose vectors were
never wrong.
"""

import re
import threading
from decimal import Decimal

import pytest
from asgiref.sync import async_to_sync
from django.conf import settings
from django.db import OperationalError, connection, models, transaction
from django.db.models import Value
from django.db.models.expressions import RawSQL
from django.test.utils import CaptureQueriesContext
from django.utils.deprecation import RemovedInDjango60Warning

import apps.core.visibility as visibility
from apps.ai.testing import STUB_EMBEDDING_MODEL
from apps.core.constants import (
    ADMINISTRATOR_ROLE_NAME,
    EMPLOYEE_ROLE_NAME,
    SOURCE_TYPES,
)
from apps.core.models import VOCABULARY_MAX_LENGTH
from apps.core.visibility import VISIBILITY_FIELD
from apps.documents.models import ContentChunk, Document
from apps.meetings.models import Meeting

pytestmark = pytest.mark.django_db

DOCUMENT_SOURCE_TYPE, MEETING_SOURCE_TYPE = SOURCE_TYPES
BOTH_ROLES = [EMPLOYEE_ROLE_NAME, ADMINISTRATOR_ROLE_NAME]
ADMINISTRATOR_ONLY = [ADMINISTRATOR_ROLE_NAME]
EMPLOYEE_ONLY = [EMPLOYEE_ROLE_NAME]

EMBEDDING = [0.25] * settings.EMBEDDING_DIMENSION
CONTENT_HASH = "c" * 64  # the length of the SHA-256 hex digest FR-08 stores
OTHER_CONTENT_HASH = "d" * 64
NOBODY = []  # a scope no role reads; used to put a bystander's chunks visibly out of step

# The three one-shot iterables D-144's review measured: each can be read once, and a second
# reader finds it empty.
ONE_SHOT = {
    "generator": lambda names: (name for name in names),
    "iter()": iter,
    "map()": lambda names: map(str, names),
}


def make_chunk(*, source_type, source_id, roles, index=0, text="A passage."):
    """A chunk stamped as ingestion stamps it (D-17), with a recognisable vector."""
    return ContentChunk.objects.create(
        source_type=source_type,
        source_id=source_id,
        chunk_index=index,
        chunk_text=text,
        embedding=list(EMBEDDING),
        embedding_model=STUB_EMBEDDING_MODEL,
        embedding_dimension=settings.EMBEDDING_DIMENSION,
        visible_to_roles=roles,
    )


def make_document(
    uploader, *, roles, chunks=2, content_hash=None, title="Board remuneration review"
):
    document = Document.objects.create(
        title=title,
        file_type="pdf",
        uploaded_by=uploader,
        visible_to_roles=roles,
        content_hash=content_hash,
    )
    for index in range(chunks):
        make_chunk(
            source_type=DOCUMENT_SOURCE_TYPE,
            source_id=document.id,
            roles=roles,
            index=index,
            text=f"Document passage {index}.",
        )
    return document


def make_meeting(*, roles, chunks=2):
    meeting = Meeting.objects.create(
        title="Board in-camera session",
        meeting_date="2026-01-05",
        transcript_text="The chair recorded a loading for directors.",
        visible_to_roles=roles,
    )
    for index in range(chunks):
        make_chunk(
            source_type=MEETING_SOURCE_TYPE,
            source_id=meeting.id,
            roles=roles,
            index=index,
            text=f"Meeting passage {index}.",
        )
    return meeting


@pytest.fixture(params=["document", "meeting"])
def source(request, employee):
    """One source of each kind, visible to both roles, carrying two stamped chunks.

    Parametrised rather than duplicated so that every test below runs against a Document and
    against a Meeting, which is what D-16's "mirrors Documents exactly" has to mean in
    practice.
    """
    if request.param == "document":
        return make_document(employee, roles=BOTH_ROLES)
    return make_meeting(roles=BOTH_ROLES)


def make_like(source, uploader):
    """Another source of the same kind as ``source``, visible to both roles, with two chunks."""
    if source.visibility_source_type == DOCUMENT_SOURCE_TYPE:
        return make_document(uploader, roles=BOTH_ROLES)
    return make_meeting(roles=BOTH_ROLES)


def put_out_of_step(source, roles):
    """Stamp this source's chunks with ``roles`` through the chunk table, which no cascade
    sees, so a cascade that reached this source would show by changing them back."""
    ContentChunk.objects.filter(
        source_type=source.visibility_source_type, source_id=source.pk
    ).update(visible_to_roles=roles)


def stamps_of(source):
    """Every stamp on this source's chunks, in chunk order."""
    return list(
        ContentChunk.objects.filter(
            source_type=source.visibility_source_type, source_id=source.id
        )
        .order_by("chunk_index")
        .values_list("visible_to_roles", flat=True)
    )


# --- The cascade itself -------------------------------------------------------------------


def test_narrowing_a_source_re_stamps_every_one_of_its_chunks(source):
    """The measured bug, as a one-line reproduction: narrow, and the chunks follow.

    "Every one" is why the fixture writes two chunks. A cascade that re-stamped the first
    chunk of a source — the one a naive ``.first()`` would reach — would satisfy a
    single-chunk test and leave every real document, which has many, half restricted.
    """
    source.visible_to_roles = ADMINISTRATOR_ONLY

    source.save()

    assert stamps_of(source) == [ADMINISTRATOR_ONLY, ADMINISTRATOR_ONLY]


def test_widening_a_source_re_stamps_its_chunks_too(source):
    """A source restricted by mistake is answerable again once the mistake is corrected.

    The cascade is not a one-way ratchet towards narrower: it restores the condition "every
    chunk carries its source's scope", whichever direction that moves in. Without this, the
    correction would need a re-index of chunks whose vectors were never wrong.
    """
    source.visible_to_roles = ADMINISTRATOR_ONLY
    source.save()
    assert stamps_of(source) == [ADMINISTRATOR_ONLY, ADMINISTRATOR_ONLY]

    source.visible_to_roles = BOTH_ROLES
    source.save()

    assert stamps_of(source) == [BOTH_ROLES, BOTH_ROLES]


def test_the_cascade_moves_the_stamp_and_nothing_else(source):
    """No re-embedding. The vector, the model name, the dimension and the text are the same
    bytes afterwards, because a visibility change does not change what the passage says.

    Re-embedding here would be cost without a reason and would invite the risk R10 confusion
    the reverse way round: a re-index is what a MODEL change requires (docs/ai-provider.md
    section 4), and a scope change is not one.
    """
    before = list(
        ContentChunk.objects.filter(
            source_type=source.visibility_source_type, source_id=source.id
        )
        .order_by("chunk_index")
        .values("id", "chunk_text", "embedding_model", "embedding_dimension", "created_at")
    )
    vectors_before = [
        list(chunk.embedding)
        for chunk in ContentChunk.objects.filter(
            source_type=source.visibility_source_type, source_id=source.id
        ).order_by("chunk_index")
    ]

    source.visible_to_roles = ADMINISTRATOR_ONLY
    source.save()

    after = list(
        ContentChunk.objects.filter(
            source_type=source.visibility_source_type, source_id=source.id
        )
        .order_by("chunk_index")
        .values("id", "chunk_text", "embedding_model", "embedding_dimension", "created_at")
    )
    vectors_after = [
        list(chunk.embedding)
        for chunk in ContentChunk.objects.filter(
            source_type=source.visibility_source_type, source_id=source.id
        ).order_by("chunk_index")
    ]
    assert after == before
    assert vectors_after == vectors_before


def test_only_this_sources_chunks_are_re_stamped(source, employee):
    """The cascade is keyed on ``(source_type, source_id)`` — both halves.

    Three neighbours are planted: another source of the same kind, a source of the other
    kind, and a chunk carrying THIS source's id under the other source type. The last is the
    one that matters and the one no database could protect: ``ContentChunks.source_id`` is a
    plain UUID column with no foreign key (D-07), so nothing but the pair of columns
    distinguishes a document's chunk from a meeting's, and a cascade filtering on
    ``source_id`` alone would pass every other test in this file.
    """
    sibling = (
        make_document(employee, roles=BOTH_ROLES, chunks=1)
        if source.visibility_source_type == DOCUMENT_SOURCE_TYPE
        else make_meeting(roles=BOTH_ROLES, chunks=1)
    )
    other_kind = (
        make_meeting(roles=BOTH_ROLES, chunks=1)
        if source.visibility_source_type == DOCUMENT_SOURCE_TYPE
        else make_document(employee, roles=BOTH_ROLES, chunks=1)
    )
    impostor = make_chunk(
        source_type=(
            MEETING_SOURCE_TYPE
            if source.visibility_source_type == DOCUMENT_SOURCE_TYPE
            else DOCUMENT_SOURCE_TYPE
        ),
        source_id=source.id,  # the same identifier, the other source type
        roles=BOTH_ROLES,
        index=7,
    )

    source.visible_to_roles = ADMINISTRATOR_ONLY
    source.save()

    assert stamps_of(source) == [ADMINISTRATOR_ONLY, ADMINISTRATOR_ONLY]
    assert stamps_of(sibling) == [BOTH_ROLES]
    assert stamps_of(other_kind) == [BOTH_ROLES]
    impostor.refresh_from_db()
    assert impostor.visible_to_roles == BOTH_ROLES


def test_a_source_with_no_chunks_yet_saves_without_incident(employee):
    """Creation, and any save before ingestion has written a chunk, is a no-op cascade.

    Asserted because the cascade runs on every save that writes the column, including the
    INSERT: there is nothing to re-stamp yet and nothing may fail.
    """
    document = Document.objects.create(
        title="Nothing indexed yet",
        file_type="pdf",
        uploaded_by=employee,
        visible_to_roles=BOTH_ROLES,
    )

    document.visible_to_roles = ADMINISTRATOR_ONLY
    document.save()

    assert stamps_of(document) == []


# --- The same transaction -----------------------------------------------------------------


def test_a_failed_cascade_rolls_the_sources_own_change_back(source, monkeypatch):
    """"In the same transaction" is the half of invariant 2 that is easy to half-implement.

    The cascade is made to fail, and the assertion is about the SOURCE row: it must still
    carry the old scope. A ``post_save`` receiver on a save in autocommit — which is every
    ``document.save()`` outside an ``atomic()`` block — would have committed the narrowed
    source before the receiver ran, leaving the source restricted and its chunks wide: the
    exact state the cascade exists to prevent, arrived at by the cascade's own failure.
    """

    def boom(**kwargs):
        raise RuntimeError("the cascade failed")

    monkeypatch.setattr(visibility, "restamp_chunks", boom)
    source.visible_to_roles = ADMINISTRATOR_ONLY

    with pytest.raises(RuntimeError):
        source.save()

    assert type(source).objects.get(pk=source.pk).visible_to_roles == BOTH_ROLES
    assert stamps_of(source) == [BOTH_ROLES, BOTH_ROLES]


def test_the_cascade_is_inside_the_callers_transaction_when_there_is_one(source):
    """A caller's rollback takes the re-stamp with it, so an ingestion-style transaction that
    fails later cannot leave chunks stamped for a source change that never committed."""
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            source.visible_to_roles = ADMINISTRATOR_ONLY
            source.save()
            assert stamps_of(source) == [ADMINISTRATOR_ONLY, ADMINISTRATOR_ONLY]
            raise RuntimeError("something later in the same unit of work failed")

    assert type(source).objects.get(pk=source.pk).visible_to_roles == BOTH_ROLES
    assert stamps_of(source) == [BOTH_ROLES, BOTH_ROLES]


# --- update_fields: the cascade mirrors what the save wrote -------------------------------


def test_a_save_that_does_not_write_the_column_does_not_re_stamp(source):
    """``save(update_fields=["status"])`` is how ingestion advances a document, and it must
    not carry a visibility change with it.

    The instance here is deliberately holding a scope it never saved — the same situation as
    an instance loaded before someone else's edit. The chunks keep the scope the SOURCE ROW
    has, which is the one the source row actually has, because the cascade mirrors the write
    rather than the instance.
    """
    source.visible_to_roles = ADMINISTRATOR_ONLY  # never saved

    source.save(update_fields=["status"])

    assert type(source).objects.get(pk=source.pk).visible_to_roles == BOTH_ROLES
    assert stamps_of(source) == [BOTH_ROLES, BOTH_ROLES]


def test_a_save_naming_the_column_in_update_fields_does_re_stamp(source):
    source.visible_to_roles = ADMINISTRATOR_ONLY

    source.save(update_fields=["visible_to_roles"])

    assert stamps_of(source) == [ADMINISTRATOR_ONLY, ADMINISTRATOR_ONLY]


# --- QuerySet.update(), which no save() override and no signal can reach -------------------


def test_a_queryset_update_cascades(source):
    """``objects.filter(...).update()`` is one SQL statement: no ``save()``, no signal.

    It is reachable — ``apps/api/views.py`` writes several single-column changes this way —
    so a guarantee placed only on ``save()`` would be one convenient one-liner away from
    being bypassed, and an FR-15 bulk visibility edit is the obvious caller to write it.
    """
    updated = type(source).objects.filter(pk=source.pk).update(
        visible_to_roles=ADMINISTRATOR_ONLY
    )

    assert updated == 1
    assert stamps_of(source) == [ADMINISTRATOR_ONLY, ADMINISTRATOR_ONLY]


def test_a_queryset_update_filtered_on_the_column_being_written_still_cascades(source):
    """The rows are identified before the UPDATE, not after.

    ``filter(visible_to_roles=BOTH).update(visible_to_roles=[Administrator])`` matches nothing
    once it has run, so a cascade that re-read the queryset afterwards would silently
    re-stamp no chunks — and this is the natural shape of a bulk edit ("everything currently
    visible to both roles becomes Administrator-only").
    """
    updated = type(source).objects.filter(visible_to_roles=BOTH_ROLES).update(
        visible_to_roles=ADMINISTRATOR_ONLY
    )

    assert updated == 1
    assert stamps_of(source) == [ADMINISTRATOR_ONLY, ADMINISTRATOR_ONLY]


def test_a_queryset_update_of_another_column_leaves_the_stamps_alone(source):
    """No cascade where the column was not written, and no wasted statement either."""
    type(source).objects.filter(pk=source.pk).update(title="Renamed")

    assert stamps_of(source) == [BOTH_ROLES, BOTH_ROLES]


def test_one_queryset_update_over_two_sources_re_stamps_both(employee):
    """A bulk edit across several sources of the same kind, since that is what a queryset
    update is for. Both documents' chunks follow, and a third source's do not."""
    first = make_document(employee, roles=BOTH_ROLES)
    second = make_document(employee, roles=BOTH_ROLES)
    untouched = make_document(employee, roles=BOTH_ROLES, chunks=1)

    updated = Document.objects.filter(pk__in=[first.pk, second.pk]).update(
        visible_to_roles=EMPLOYEE_ONLY
    )

    assert updated == 2
    assert stamps_of(first) == [EMPLOYEE_ONLY, EMPLOYEE_ONLY]
    assert stamps_of(second) == [EMPLOYEE_ONLY, EMPLOYEE_ONLY]
    assert stamps_of(untouched) == [BOTH_ROLES]


def test_a_related_manager_update_cascades_too(employee):
    """``user.uploaded_documents.update(...)`` goes through the same queryset class, so the
    reverse accessor is not a second door. Asserted rather than assumed: Django builds the
    related manager from the model's default manager, which is now the cascading one."""
    document = make_document(employee, roles=BOTH_ROLES)

    employee.uploaded_documents.update(visible_to_roles=ADMINISTRATOR_ONLY)

    assert stamps_of(document) == [ADMINISTRATOR_ONLY, ADMINISTRATOR_ONLY]


def test_a_queryset_update_reads_the_stored_scope_back_rather_than_the_argument(employee):
    """An expression, not a list: the cascade stamps what the database stored.

    ``array_remove(visible_to_roles, 'Employee')`` produces a DIFFERENT result per row, so
    there is no single value in ``kwargs`` to copy onto the chunks, and the two documents
    must end up with two different stamps. A cascade that trusted the argument would stamp
    both chunks with an SQL expression object or with one row's answer for both.
    """
    from django.contrib.postgres.fields import ArrayField
    from django.db.models import CharField, F, Func, Value

    wide = make_document(employee, roles=BOTH_ROLES, chunks=1)
    already_narrow = make_document(employee, roles=EMPLOYEE_ONLY, chunks=1)

    Document.objects.filter(pk__in=[wide.pk, already_narrow.pk]).update(
        visible_to_roles=Func(
            F("visible_to_roles"),
            Value(EMPLOYEE_ROLE_NAME),
            function="array_remove",
            output_field=ArrayField(CharField(max_length=VOCABULARY_MAX_LENGTH)),
        )
    )

    assert stamps_of(wide) == [ADMINISTRATOR_ONLY]
    assert stamps_of(already_narrow) == [[]]  # every role removed: readable by nobody
    # And the sources agree with their chunks, which is the whole condition the cascade keeps.
    assert Document.objects.get(pk=wide.pk).visible_to_roles == ADMINISTRATOR_ONLY
    assert Document.objects.get(pk=already_narrow.pk).visible_to_roles == []


# --- The write-path matrix: the condition, over every ORM path that reaches the column ----
#
# WHY THIS EXISTS AND WHAT SHAPE IT IS, because the shape is the point (Stage 4 item 12a,
# D-47's corrected table).
#
# The tests above each exercise one path and assert the stamp that path should have produced.
# This matrix asserts something weaker per case and stronger overall: **the condition
# invariant 2 states** — every chunk carries its source's scope — read from the SOURCE ROW
# rather than compared against a constant the test chose. It never asserts that
# ``restamp_chunks`` was called, that ``update()`` was routed anywhere, or that any particular
# code path ran.
#
# That is deliberate, and the reason is ``bulk_update``. It cascades only because Django
# implements it internally as ``self.filter(pk__in=pks).update(**kwargs)``, inheriting
# ``VisibilityCascadeQuerySet.update`` BY ACCIDENT. So the coverage of that path rests on a
# dependency's implementation detail: a Django release reimplementing it as a single
# ``CASE WHEN`` statement would make invariant 2 false again, and a test asserting "the
# override was called" would either still pass or fail for the wrong reason. A test asserting
# the CONDITION fails on that upgrade, and does not fail when this module is refactored.
#
# Parametrised over Document and Meeting through the ``source`` fixture, because D-16's
# "mirrors Documents exactly" has to mean it for every path and not only for ``save()``.


def assert_every_chunk_carries_its_sources_scope(source):
    """Invariant 2's condition, asserted against the stored source row. Returns that scope.

    The expected value is READ FROM THE DATABASE, not passed in: the assertion is that the
    two agree, which is the whole of the invariant, and a test that compared both to a
    literal could pass while the source row held something else entirely.
    """
    stored = type(source)._default_manager.get(pk=source.pk).visible_to_roles
    stamps = stamps_of(source)
    assert stamps, "the fixture must leave chunks for the cascade to be wrong about"
    assert all(stamp == stored for stamp in stamps), (
        f"source carries {stored}; its chunks carry {stamps}"
    )
    return stored


def _narrow_by_save(source):
    source.visible_to_roles = ADMINISTRATOR_ONLY
    source.save()


def _narrow_by_save_with_update_fields(source):
    source.visible_to_roles = ADMINISTRATOR_ONLY
    source.save(update_fields=[VISIBILITY_FIELD])


def _narrow_by_queryset_update(source):
    type(source).objects.filter(pk=source.pk).update(visible_to_roles=ADMINISTRATOR_ONLY)


def _narrow_by_queryset_update_filtered_on_the_column(source):
    type(source).objects.filter(visible_to_roles=BOTH_ROLES).update(
        visible_to_roles=ADMINISTRATOR_ONLY
    )


def _narrow_by_expression_update(source):
    """``array_remove(visible_to_roles, 'Employee')``: a value only the database computes."""
    from django.contrib.postgres.fields import ArrayField
    from django.db.models import CharField, F, Func, Value

    type(source).objects.filter(pk=source.pk).update(
        visible_to_roles=Func(
            F(VISIBILITY_FIELD),
            Value(EMPLOYEE_ROLE_NAME),
            function="array_remove",
            output_field=ArrayField(CharField(max_length=VOCABULARY_MAX_LENGTH)),
        )
    )


def _narrow_by_bulk_update(source):
    source.visible_to_roles = ADMINISTRATOR_ONLY
    type(source).objects.bulk_update([source], [VISIBILITY_FIELD])


def _narrow_by_update_or_create(source):
    type(source).objects.update_or_create(
        pk=source.pk, defaults={VISIBILITY_FIELD: ADMINISTRATOR_ONLY}
    )


def _narrow_by_bulk_create_upsert(source):
    """``INSERT ... ON CONFLICT DO UPDATE`` over the source's own row: no ``save()``, no
    ``update()`` (D-144). The conflict target is ``"pk"`` here; a conflict on another unique
    column, where ``obj.pk`` is not the row written, has its own test below."""
    source.visible_to_roles = ADMINISTRATOR_ONLY
    type(source).objects.bulk_create(
        [source],
        update_conflicts=True,
        update_fields=[VISIBILITY_FIELD],
        unique_fields=["pk"],
    )


WRITE_PATHS = {
    "save": _narrow_by_save,
    "save(update_fields)": _narrow_by_save_with_update_fields,
    "update()": _narrow_by_queryset_update,
    "update() filtered on the column": _narrow_by_queryset_update_filtered_on_the_column,
    "expression update": _narrow_by_expression_update,
    "bulk_update()": _narrow_by_bulk_update,
    "update_or_create()": _narrow_by_update_or_create,
    "bulk_create(update_conflicts=True)": _narrow_by_bulk_create_upsert,
}


@pytest.mark.parametrize("write_path", list(WRITE_PATHS.values()), ids=list(WRITE_PATHS))
def test_every_orm_write_path_that_reaches_the_column_keeps_the_condition(source, write_path):
    """Invariant 2's condition after a narrowing written by each ORM path in turn.

    Two assertions per case, and both are needed. The first is that the SOURCE actually
    changed — otherwise a path that silently wrote nothing would satisfy the condition
    vacuously, chunks and source agreeing on the old value. The second is the condition
    itself, read from the source row.

    ``bulk_update`` is the case this exists for: it is green today by inheritance from
    ``update()``, and it is the one a Django release can break without touching this
    repository.
    """
    write_path(source)

    stored = assert_every_chunk_carries_its_sources_scope(source)
    assert stored == ADMINISTRATOR_ONLY  # the write happened; the condition is not vacuous


COVERED_ROWS = (
    "``save()``",
    "``QuerySet.update()``",
    "``bulk_update()``",
    "``update_or_create()``",
    "``bulk_create(update_conflicts=True, update_fields=[...])``",
)
UNCOVERED_ROWS = (
    "``_base_manager``: ``update()``, upsert, ``bulk_update()``",
    "any other queryset, e.g. ``QuerySet(model=Document)``",
    "deserialization's raw save (``loaddata``)",
    "a direct ``save_base()`` call",
    "a ``RunPython`` data migration's historical model",
    "a direct write to ``ContentChunk.visible_to_roles``",
    "raw SQL, ``psql``",
)


def test_the_matrix_covers_every_path_the_module_docstring_claims(source):
    """The docstring's table and this file must not drift apart, in either direction.

    D-47's table was wrong for thirteen days in the direction that suppresses tests. This
    asserts two things about the table in ``apps/core/visibility.py``, each read from a row's
    own "cascades" column:

    - Each path in ``COVERED_ROWS`` is marked as cascading, so a row flipped back to "no"
      fails, and it appears in the matrix above.
    - Each route in ``UNCOVERED_ROWS`` is still listed and still marked "no". The table then
      cannot again claim fewer gaps than there are, as it did when it said only raw SQL
      remained.

    Closing one of those routes means moving its row from one tuple to the other, with a case
    in the matrix. The upsert moved under D-144; until then the table called it a known hole,
    and a test pinned that.
    """
    import apps.core.visibility as module

    claimed = module.__doc__
    for path in COVERED_ROWS:
        assert re.search(rf"^{re.escape(path)}\s{{2,}}\**yes", claimed, re.MULTILINE), path
    for path in UNCOVERED_ROWS:
        assert re.search(rf"^{re.escape(path)}\s{{2,}}no\b", claimed, re.MULTILINE), path
    assert set(WRITE_PATHS) >= {
        "save",
        "save(update_fields)",
        "update()",
        "update() filtered on the column",
        "expression update",
        "bulk_update()",
        "update_or_create()",
        "bulk_create(update_conflicts=True)",
    }


# --- bulk_create(update_conflicts=True): an INSERT neither save() nor update() sees --------
#
# Closed under D-144. From 25 September 2026 until then this section held one test that
# PINNED the hole, ``test_bulk_create_upsert_is_a_known_hole_and_does_not_cascade``: it
# asserted that an upsert left the chunks wide, so that closing the hole would fail it and the
# failure would be the notification. Run against the fix before it was replaced, it failed for
# both sources at exactly that assertion. The matrix above now carries the upsert; the tests
# below cover what a conflict on the source's own pk cannot show.


def test_an_upsert_conflicting_on_content_hash_re_stamps_the_stored_rows_chunks(employee):
    """The rows are found by ``unique_fields``, because ``obj.pk`` is not the row written.

    The upsert carries a NEW instance: its own freshly generated pk, the stored document's
    ``content_hash`` and a narrower scope. It conflicts on ``content_hash``, so Postgres
    updates the STORED row, whose pk is the original one, and Django leaves the new instance's
    pk as it was. A cascade keyed on ``obj.pk`` would look for a row that does not exist and
    re-stamp nothing, leaving the stored document narrowed and its chunks wide.

    Documents only: ``content_hash`` is the one unique column either source has besides its
    pk. ``Meeting`` has none, so a meeting upsert can only conflict on its pk, which the matrix
    covers.
    """
    stored = make_document(employee, roles=BOTH_ROLES, content_hash=CONTENT_HASH)
    incoming = Document(
        title="Board remuneration review, uploaded again",
        file_type="pdf",
        uploaded_by=employee,
        content_hash=CONTENT_HASH,
        visible_to_roles=ADMINISTRATOR_ONLY,
    )
    assert incoming.pk != stored.pk  # a uuid4 of its own before the INSERT

    Document.objects.bulk_create(
        [incoming],
        update_conflicts=True,
        update_fields=[VISIBILITY_FIELD],
        unique_fields=["content_hash"],
    )

    assert not Document.objects.filter(pk=incoming.pk).exists()  # it conflicted: no new row
    assert assert_every_chunk_carries_its_sources_scope(stored) == ADMINISTRATOR_ONLY


def test_a_hashless_object_in_a_content_hash_upsert_is_matched_by_its_own_pk(employee):
    """NULL never conflicts, so an object with no hash was inserted as a row of its own.

    Matching it on ``content_hash=None`` would mean ``IS NULL`` and sweep every hashless
    document into the cascade. The bystander's chunks are put out of step through the chunk
    table directly, which no cascade sees, so that a cascade reaching the bystander would show:
    its chunks must be left exactly as they were.
    """
    bystander = make_document(employee, roles=BOTH_ROLES)  # hashless too
    ContentChunk.objects.filter(
        source_type=DOCUMENT_SOURCE_TYPE, source_id=bystander.pk
    ).update(visible_to_roles=EMPLOYEE_ONLY)
    incoming = Document(
        title="A record with no stored original",
        file_type="pdf",
        uploaded_by=employee,
        visible_to_roles=ADMINISTRATOR_ONLY,
    )

    Document.objects.bulk_create(
        [incoming],
        update_conflicts=True,
        update_fields=[VISIBILITY_FIELD],
        unique_fields=["content_hash"],
    )

    assert Document.objects.get(pk=incoming.pk).visible_to_roles == ADMINISTRATOR_ONLY
    assert stamps_of(bystander) == [EMPLOYEE_ONLY, EMPLOYEE_ONLY]


def test_a_failed_cascade_rolls_the_upsert_back(source, monkeypatch):
    """The upsert and its re-stamp commit together or not at all, as ``save()``'s do.

    ``bulk_create`` opens an ``atomic(savepoint=False)`` of its own, but the re-stamp runs after
    that block has closed, and inside a caller's transaction the block has no savepoint to roll
    back to anyway. Only the override's own ``atomic()`` makes the two writes one unit, so
    without it a failed re-stamp leaves the source narrowed and its chunks wide.
    """

    def boom(**kwargs):
        raise RuntimeError("the cascade failed")

    monkeypatch.setattr(visibility, "restamp_chunks", boom)
    source.visible_to_roles = ADMINISTRATOR_ONLY

    with pytest.raises(RuntimeError):
        type(source).objects.bulk_create(
            [source],
            update_conflicts=True,
            update_fields=[VISIBILITY_FIELD],
            unique_fields=["pk"],
        )

    assert type(source).objects.get(pk=source.pk).visible_to_roles == BOTH_ROLES
    assert stamps_of(source) == [BOTH_ROLES, BOTH_ROLES]


def test_an_upsert_that_does_not_write_the_column_does_not_touch_the_chunks(source):
    """The cascade mirrors what the upsert wrote, as ``save(update_fields=...)`` does.

    The instance holds a scope it never writes: the upsert's ``update_fields`` is ``title``.
    The override reads the stored scope back rather than taking the instance's, so a re-stamp
    here would write nothing wrong, and the stamps alone cannot tell a guarded upsert from an
    unguarded one. The statements can: none may reach the chunk table.
    """
    source.visible_to_roles = ADMINISTRATOR_ONLY  # never written: not in update_fields
    source.title = "Renamed by an upsert"

    with CaptureQueriesContext(connection) as queries:
        type(source).objects.bulk_create(
            [source],
            update_conflicts=True,
            update_fields=["title"],
            unique_fields=["pk"],
        )

    stored = type(source).objects.get(pk=source.pk)
    assert stored.title == "Renamed by an upsert"  # the upsert did write
    assert stored.visible_to_roles == BOTH_ROLES
    assert stamps_of(source) == [BOTH_ROLES, BOTH_ROLES]
    assert [q["sql"] for q in queries.captured_queries if "content_chunks" in q["sql"]] == []


def test_abulk_create_reaches_the_same_cascade(source):
    """Django implements ``abulk_create`` as ``sync_to_async(self.bulk_create)``, so it lands on
    the override. Driven through ``async_to_sync``, which runs that sync call on this thread and
    so inside this test's transaction, as Django's own test case runs an async test."""
    source.visible_to_roles = ADMINISTRATOR_ONLY

    async def upsert():
        await type(source).objects.abulk_create(
            [source],
            update_conflicts=True,
            update_fields=[VISIBILITY_FIELD],
            unique_fields=["pk"],
        )

    async_to_sync(upsert)()

    assert assert_every_chunk_carries_its_sources_scope(source) == ADMINISTRATOR_ONLY


def test_a_related_manager_upsert_cascades_too(employee):
    """``user.uploaded_documents.bulk_create(...)`` reaches the same override. Django builds the
    related manager from the default manager and gives it no ``bulk_create`` of its own, so the
    module docstring's "through a related manager" is asserted here rather than assumed.
    Documents only: ``Meeting`` has no foreign key of its own and no many-to-many field points
    at it, so no related manager returns meetings."""
    document = make_document(employee, roles=BOTH_ROLES)
    document.visible_to_roles = ADMINISTRATOR_ONLY

    employee.uploaded_documents.bulk_create(
        [document],
        update_conflicts=True,
        update_fields=[VISIBILITY_FIELD],
        unique_fields=["pk"],
    )

    assert assert_every_chunk_carries_its_sources_scope(document) == ADMINISTRATOR_ONLY


# --- What the fix's review found: many rows, iterators, an empty batch, a key stored differently
#
# D-144's security review and requirements audit both ran on the first version of the fix
# (``cc3e812``), and each test in this section answers one of their findings:
#
# - The tests for iterators, the empty batch and the padded key fail against that version.
# - The many-row tests pass against it. They exist because nothing failed when the reviewers
#   broke it to match only the first object, or to stamp every row with the first row's
#   scope.


@pytest.mark.parametrize("batch_size", [None, 1], ids=["one statement", "batch_size=1"])
def test_one_upsert_narrowing_two_sources_to_different_scopes_re_stamps_each(
    source, employee, batch_size
):
    """Every row the upsert wrote gets its own stored scope, and no other row is touched.

    Two sources of the fixture's kind are narrowed to DIFFERENT scopes in one call. A cascade
    that matched only the first object, or stamped every row with the first row's scope,
    passes every single-row test in this file; this is the test that fails it. ``batch_size=1``
    makes each object its own INSERT, so the rows are written by separate statements and must
    all still be found. The bystander's chunks are put out of step first, so a cascade that
    reached past the rows written would change them.
    """
    second = make_like(source, employee)
    bystander = make_like(source, employee)
    put_out_of_step(bystander, NOBODY)
    source.visible_to_roles = ADMINISTRATOR_ONLY
    second.visible_to_roles = EMPLOYEE_ONLY

    type(source).objects.bulk_create(
        [source, second],
        batch_size=batch_size,
        update_conflicts=True,
        update_fields=[VISIBILITY_FIELD],
        unique_fields=["pk"],
    )

    assert assert_every_chunk_carries_its_sources_scope(source) == ADMINISTRATOR_ONLY
    assert assert_every_chunk_carries_its_sources_scope(second) == EMPLOYEE_ONLY
    assert stamps_of(bystander) == [NOBODY, NOBODY]


@pytest.mark.parametrize("batch_size", [None, 1], ids=["one statement", "batch_size=1"])
def test_one_upsert_with_two_content_hash_conflicts_re_stamps_both_stored_rows(
    employee, batch_size
):
    """Two new instances, each conflicting on a different stored document's hash and narrowed
    to a different scope: both STORED rows' chunks follow, each with its own scope, and neither
    new instance's pk names a row. Documents only, as for the single conflict above."""
    first = make_document(employee, roles=BOTH_ROLES, content_hash=CONTENT_HASH)
    second = make_document(employee, roles=BOTH_ROLES, content_hash=OTHER_CONTENT_HASH)
    bystander = make_document(employee, roles=BOTH_ROLES)
    put_out_of_step(bystander, NOBODY)
    incoming = [
        Document(
            title="The first, uploaded again",
            file_type="pdf",
            uploaded_by=employee,
            content_hash=CONTENT_HASH,
            visible_to_roles=ADMINISTRATOR_ONLY,
        ),
        Document(
            title="The second, uploaded again",
            file_type="pdf",
            uploaded_by=employee,
            content_hash=OTHER_CONTENT_HASH,
            visible_to_roles=EMPLOYEE_ONLY,
        ),
    ]

    Document.objects.bulk_create(
        incoming,
        batch_size=batch_size,
        update_conflicts=True,
        update_fields=[VISIBILITY_FIELD],
        unique_fields=["content_hash"],
    )

    assert not Document.objects.filter(pk__in=[obj.pk for obj in incoming]).exists()
    assert assert_every_chunk_carries_its_sources_scope(first) == ADMINISTRATOR_ONLY
    assert assert_every_chunk_carries_its_sources_scope(second) == EMPLOYEE_ONLY
    assert stamps_of(bystander) == [NOBODY, NOBODY]


def test_two_objects_naming_one_row_from_separate_statements_count_as_one_row(employee):
    """The count check counts rows, not objects.

    With ``batch_size=1`` each object is its own INSERT, so two objects carrying the same
    ``content_hash`` both succeed and the second wins; one statement would refuse them. The
    read-back finds one row for the two objects. That is the right count, not a short one, so
    the upsert must not be refused, and the row's chunks carry the second object's scope.
    """
    stored = make_document(employee, roles=BOTH_ROLES, content_hash=CONTENT_HASH)
    incoming = [
        Document(
            title=f"Uploaded again, {roles}",
            file_type="pdf",
            uploaded_by=employee,
            content_hash=CONTENT_HASH,
            visible_to_roles=roles,
        )
        for roles in (ADMINISTRATOR_ONLY, EMPLOYEE_ONLY)
    ]

    Document.objects.bulk_create(
        incoming,
        batch_size=1,
        update_conflicts=True,
        update_fields=[VISIBILITY_FIELD],
        unique_fields=["content_hash"],
    )

    assert assert_every_chunk_carries_its_sources_scope(stored) == EMPLOYEE_ONLY


@pytest.mark.parametrize("one_shot", list(ONE_SHOT.values()), ids=list(ONE_SHOT))
def test_an_upsert_given_unique_fields_as_an_iterator_still_re_stamps(source, one_shot):
    """Django reads ``unique_fields`` and so does the override. An iterator read once reached
    the override empty, and the re-stamp was silently skipped."""
    source.visible_to_roles = ADMINISTRATOR_ONLY

    type(source).objects.bulk_create(
        [source],
        update_conflicts=True,
        update_fields=[VISIBILITY_FIELD],
        unique_fields=one_shot(["pk"]),
    )

    assert assert_every_chunk_carries_its_sources_scope(source) == ADMINISTRATOR_ONLY


@pytest.mark.parametrize("one_shot", list(ONE_SHOT.values()), ids=list(ONE_SHOT))
def test_an_upsert_given_update_fields_as_an_iterator_naming_the_column_cascades(
    source, one_shot
):
    source.visible_to_roles = ADMINISTRATOR_ONLY

    type(source).objects.bulk_create(
        [source],
        update_conflicts=True,
        update_fields=one_shot([VISIBILITY_FIELD]),
        unique_fields=["pk"],
    )

    assert assert_every_chunk_carries_its_sources_scope(source) == ADMINISTRATOR_ONLY


@pytest.mark.parametrize("one_shot", list(ONE_SHOT.values()), ids=list(ONE_SHOT))
def test_an_upsert_given_update_fields_as_an_iterator_not_naming_the_column_succeeds(
    source, one_shot
):
    """The guard read ``update_fields`` to look for the column, which emptied an iterator
    before Django saw it, so Django refused every upsert given one, including one that never
    wrote the column."""
    source.title = "Renamed by an upsert"
    source.visible_to_roles = ADMINISTRATOR_ONLY  # never written: not in update_fields

    type(source).objects.bulk_create(
        [source],
        update_conflicts=True,
        update_fields=one_shot(["title"]),
        unique_fields=["pk"],
    )

    assert type(source).objects.get(pk=source.pk).title == "Renamed by an upsert"
    assert assert_every_chunk_carries_its_sources_scope(source) == BOTH_ROLES


@pytest.mark.parametrize("model", [Document, Meeting], ids=["document", "meeting"])
def test_an_empty_upsert_without_unique_fields_returns_an_empty_list(model):
    """Django returns an empty batch before it checks a single option, so stock Django answers
    ``[]`` even without ``unique_fields``, and issues no SQL. The override must do the same,
    rather than read the options or open a transaction for nothing."""
    with CaptureQueriesContext(connection) as queries:
        returned = model.objects.bulk_create(
            [], update_conflicts=True, update_fields=[VISIBILITY_FIELD]
        )

    assert returned == []
    assert queries.captured_queries == []


def test_an_upsert_whose_key_the_database_stores_differently_is_refused_and_rolled_back(
    employee,
):
    """Fail closed: a row the read-back cannot find is a row whose chunks cannot be re-stamped.

    Postgres stores a varchar value padded with spaces past its length without the padding, so
    this upsert conflicts with the stored document and narrows it, while the read-back,
    matching the value as sent, finds nothing. Unrefused, that leaves the stored row narrowed
    and its chunks wide. The override counts the rows it read back against the rows it wrote
    and, finding one missing, raises inside its ``atomic()``: the INSERT is undone, and the
    source and its chunks are as they were. FR-08 always stores a 64-character hex digest, so
    this guards a route nothing takes today.
    """
    stored = make_document(employee, roles=BOTH_ROLES, content_hash=CONTENT_HASH)
    padded = Document(
        title="The same bytes, a padded hash",
        file_type="pdf",
        uploaded_by=employee,
        content_hash=CONTENT_HASH + "   ",
        visible_to_roles=ADMINISTRATOR_ONLY,
    )

    with pytest.raises(visibility.UpsertCascadeError):
        Document.objects.bulk_create(
            [padded],
            update_conflicts=True,
            update_fields=[VISIBILITY_FIELD],
            unique_fields=["content_hash"],
        )

    assert Document.objects.get(pk=stored.pk).visible_to_roles == BOTH_ROLES
    assert stamps_of(stored) == [BOTH_ROLES, BOTH_ROLES]


@pytest.mark.parametrize("one_shot", list(ONE_SHOT.values()), ids=list(ONE_SHOT))
def test_a_save_given_update_fields_as_an_iterator_naming_the_column_cascades(source, one_shot):
    """``save()`` had the same defect as the upsert's guard, from D-47 onwards: the mixin read
    ``update_fields`` to look for the column, so an iterator reached Django empty, and Django
    failed its own assertion."""
    source.visible_to_roles = ADMINISTRATOR_ONLY

    source.save(update_fields=one_shot([VISIBILITY_FIELD]))

    assert assert_every_chunk_carries_its_sources_scope(source) == ADMINISTRATOR_ONLY


@pytest.mark.parametrize("one_shot", list(ONE_SHOT.values()), ids=list(ONE_SHOT))
def test_a_save_given_update_fields_as_an_iterator_not_naming_the_column_succeeds(
    source, one_shot
):
    source.title = "Renamed by a save"
    source.visible_to_roles = ADMINISTRATOR_ONLY  # never written: not in update_fields

    source.save(update_fields=one_shot(["title"]))

    assert type(source).objects.get(pk=source.pk).title == "Renamed by a save"
    assert assert_every_chunk_carries_its_sources_scope(source) == BOTH_ROLES


# --- save()'s arguments given positionally (D-144's third round) ---------------------------
#
# Django 5.2 still accepts ``save(force_insert, force_update, using, update_fields)``
# positionally, with a deprecation warning. The mixin read ``update_fields`` from the keywords
# alone, so a positional one went unseen. That hole dated from D-47's override and was found
# during D-144's second round. Each call below is checked for Django's warning, which the
# mixin now emits itself because it passes only keywords on.

POSITIONAL_SAVE_WARNING = r"Passing positional arguments to save\(\) is deprecated"


def other_status(source):
    """A status from the source's own vocabulary that it does not hold now."""
    choices = type(source)._meta.get_field("status").choices
    return next(value for value, _ in choices if value != source.status)


def test_a_positional_update_fields_not_naming_the_column_leaves_the_chunks_at_the_stored_scope(
    source,
):
    """The hole itself: a stale instance must not push its wider scope onto the chunks.

    The source is narrowed through a cascading write elsewhere, so its row and its chunks say
    Administrator-only while this instance still holds both roles in memory. Saving it with
    ``update_fields`` given positionally as ``["status"]`` makes Django write only the status.
    A mixin that did not see that ``update_fields`` cascaded the instance's wider scope,
    leaving the chunks wider than their source. The status changes too, so the save is seen to
    have happened.
    """
    type(source).objects.filter(pk=source.pk).update(visible_to_roles=ADMINISTRATOR_ONLY)
    assert source.visible_to_roles == BOTH_ROLES  # this instance is now stale
    source.status = new_status = other_status(source)

    with pytest.warns(RemovedInDjango60Warning, match=POSITIONAL_SAVE_WARNING):
        source.save(False, False, None, ["status"])

    assert type(source).objects.get(pk=source.pk).status == new_status
    assert assert_every_chunk_carries_its_sources_scope(source) == ADMINISTRATOR_ONLY


def test_a_positional_update_fields_naming_the_column_cascades(source):
    source.visible_to_roles = ADMINISTRATOR_ONLY

    with pytest.warns(RemovedInDjango60Warning, match=POSITIONAL_SAVE_WARNING):
        source.save(False, False, None, [VISIBILITY_FIELD])

    assert assert_every_chunk_carries_its_sources_scope(source) == ADMINISTRATOR_ONLY


def test_a_save_argument_given_positionally_and_by_keyword_raises_and_writes_nothing(source):
    """Django's own error and message, raised before anything is written."""
    source.visible_to_roles = ADMINISTRATOR_ONLY

    with pytest.raises(
        TypeError, match=r"Model\.save\(\) got multiple values for argument 'update_fields'"
    ), pytest.warns(RemovedInDjango60Warning, match=POSITIONAL_SAVE_WARNING):
        source.save(False, False, None, ["status"], update_fields=[VISIBILITY_FIELD])

    assert type(source).objects.get(pk=source.pk).visible_to_roles == BOTH_ROLES
    assert stamps_of(source) == [BOTH_ROLES, BOTH_ROLES]


def test_too_many_positional_save_arguments_raise_and_write_nothing(source):
    """Django's own error and message. Without the check, the fifth argument would be dropped
    and the save would go ahead and cascade."""
    source.visible_to_roles = ADMINISTRATOR_ONLY

    with pytest.raises(
        TypeError,
        match=r"Model\.save\(\) takes from 1 to 5 positional arguments but 6 were given",
    ), pytest.warns(RemovedInDjango60Warning, match=POSITIONAL_SAVE_WARNING):
        source.save(False, False, None, [VISIBILITY_FIELD], "one argument too many")

    assert type(source).objects.get(pk=source.pk).visible_to_roles == BOTH_ROLES
    assert stamps_of(source) == [BOTH_ROLES, BOTH_ROLES]


# --- D-144's fourth round: the count check's keys, a NULLS NOT DISTINCT arbiter, update()'s race
#
# The re-review of the third round found two ways to fool the upsert's count check. Its keys
# were Python values, so values Python calls equal collapsed into one, and values Python tells
# apart, though the database does not, stayed two. A NULL key's term could find a row the upsert
# never wrote. It also found a race in update(), pre-existing since D-47.


def another_instance_of(source, **changes):
    """A second in-memory instance of the source's row, with ``changes`` applied."""
    values = {
        field.attname: getattr(source, field.attname) for field in source._meta.concrete_fields
    }
    values.update(changes)
    return type(source)(**values)


@pytest.mark.parametrize(
    "pair",
    [(1, True), (1, 1.0), (Decimal("1.0"), Decimal("1.00"))],
    ids=["1 and True", "1 and 1.0", "Decimal 1.0 and 1.00"],
)
def test_keys_python_calls_equal_but_the_database_stores_apart_count_as_two_rows(
    employee, pair
):
    """1 and True are equal in Python and hash alike, so as raw values they were one key.

    The upsert narrowed both stored rows, the one term found one of them, the count passed,
    and the other was left narrowed with wide chunks. Sent to a varchar column they are '1' and
    'True': two values, two rows, two terms. The same holds for 1 and 1.0, and for two Decimals
    that differ only in their exponent.
    """
    first, second = [
        make_document(employee, roles=BOTH_ROLES, content_hash=str(value)) for value in pair
    ]
    incoming = [
        Document(
            title=f"Uploaded again under {value!r}",
            file_type="pdf",
            uploaded_by=employee,
            content_hash=value,
            visible_to_roles=roles,
        )
        for value, roles in zip(pair, (ADMINISTRATOR_ONLY, EMPLOYEE_ONLY))
    ]

    Document.objects.bulk_create(
        incoming,
        update_conflicts=True,
        update_fields=[VISIBILITY_FIELD],
        unique_fields=["content_hash"],
    )

    assert assert_every_chunk_carries_its_sources_scope(first) == ADMINISTRATOR_ONLY
    assert assert_every_chunk_carries_its_sources_scope(second) == EMPLOYEE_ONLY


def test_one_row_named_by_its_uuid_and_by_its_string_counts_as_one(source):
    """A UUID and its string are two Python keys but one uuid. With ``batch_size=1`` both
    objects are written, the second over the first; one statement would refuse them. Counted
    by raw value that was two rows written and one read back, so a correct upsert was refused.
    """
    by_uuid = another_instance_of(source, visible_to_roles=ADMINISTRATOR_ONLY)
    by_string = another_instance_of(source, id=str(source.pk), visible_to_roles=EMPLOYEE_ONLY)

    type(source).objects.bulk_create(
        [by_uuid, by_string],
        batch_size=1,
        update_conflicts=True,
        update_fields=[VISIBILITY_FIELD],
        unique_fields=["pk"],
    )

    assert assert_every_chunk_carries_its_sources_scope(source) == EMPLOYEE_ONLY


def test_one_row_named_by_7_and_by_its_text_counts_as_one(employee):
    """The varchar case of the same: 7 and "7" are two Python keys but one varchar value."""
    stored = make_document(employee, roles=BOTH_ROLES, content_hash="7")
    incoming = [
        Document(
            title=f"Uploaded again under {value!r}",
            file_type="pdf",
            uploaded_by=employee,
            content_hash=value,
            visible_to_roles=roles,
        )
        for value, roles in ((7, ADMINISTRATOR_ONLY), ("7", EMPLOYEE_ONLY))
    ]

    Document.objects.bulk_create(
        incoming,
        batch_size=1,
        update_conflicts=True,
        update_fields=[VISIBILITY_FIELD],
        unique_fields=["content_hash"],
    )

    assert assert_every_chunk_carries_its_sources_scope(stored) == EMPLOYEE_ONLY


def replace_unique_constraints(model, definition):
    """Replace the table's unique constraints with one, inside the test's transaction.

    Postgres runs DDL transactionally, so the test's rollback restores the originals. Call it
    before the test writes to the table: a deferred foreign-key check still pending on the
    table makes Postgres refuse ``ALTER TABLE``.
    """
    table = connection.ops.quote_name(model._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass AND contype = 'u'",
            [model._meta.db_table],
        )
        replaced = [name for (name,) in cursor.fetchall()]
        for name in replaced:
            cursor.execute(f"ALTER TABLE {table} DROP CONSTRAINT {connection.ops.quote_name(name)}")
        cursor.execute(f"ALTER TABLE {table} ADD CONSTRAINT d144_replacement_unique {definition}")
    assert replaced, "the table's own unique constraint was there to replace"


def test_a_null_key_upsert_that_updated_another_row_is_refused(employee):
    """A NULL key's term must not find a row the upsert never wrote.

    ``content_hash``'s constraint is replaced, inside this test's transaction, by
    ``UNIQUE NULLS NOT DISTINCT``. Postgres runs the DDL transactionally, so the test's
    rollback restores the original constraint. Under it, NULL does conflict, so an object
    with no hash updates the one hashless row, even though its pk names a different stored
    row. Matched by pk alone, the term found that other, untouched row, and the count passed.
    The hashless row was left narrowed with wide chunks. Matched by pk with the hash still
    NULL, the term finds nothing, and the upsert is refused and rolled back.
    """
    replace_unique_constraints(Document, "UNIQUE NULLS NOT DISTINCT (content_hash)")
    hashless = make_document(employee, roles=BOTH_ROLES)
    hashed = make_document(employee, roles=BOTH_ROLES, content_hash=CONTENT_HASH)
    incoming = Document(
        title="No hash, and the pk of another row",
        file_type="pdf",
        uploaded_by=employee,
        visible_to_roles=ADMINISTRATOR_ONLY,
    )
    incoming.pk = hashed.pk

    with pytest.raises(visibility.UpsertCascadeError):
        Document.objects.bulk_create(
            [incoming],
            update_conflicts=True,
            update_fields=[VISIBILITY_FIELD],
            unique_fields=["content_hash"],
        )

    assert Document.objects.get(pk=hashless.pk).visible_to_roles == BOTH_ROLES
    assert stamps_of(hashless) == [BOTH_ROLES, BOTH_ROLES]
    assert stamps_of(hashed) == [BOTH_ROLES, BOTH_ROLES]


WORKER_TIMEOUT_SECONDS = 10


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_a_row_another_connection_moves_into_the_filter_mid_update_is_left_alone(
    employee, monkeypatch
):
    """update() reads the keys in one statement and updates in another.

    Under READ COMMITTED a row another connection commits into the filter between the two
    statements was updated but, never read, not re-stamped. A second connection, on its own
    thread, moves a row into the filter at exactly that point. The UPDATE is now held to the
    keys read, so that row is not updated at all, and source and chunks still agree.

    ``transaction=True`` because the other connection cannot see uncommitted rows.
    ``serialized_rollback=True`` because every transactional test here must have it: it
    reloads the rows the migrations seeded, the roles among them, that the flush after a
    transactional test removes (``apps/documents/tests/test_classification_lock_order.py``).
    Every wait has a timeout, so a regression fails rather than hangs.
    """
    identified = make_document(employee, roles=BOTH_ROLES)
    late = make_document(employee, roles=BOTH_ROLES)
    Document.objects.filter(pk=identified.pk).update(department="Finance")
    real_update = models.QuerySet.update
    moved = []

    def move_late_into_the_filter():
        try:
            Document.objects.filter(pk=late.pk).update(department="Finance")
        finally:
            connection.close()  # this thread's own connection

    def update_after_the_other_connection_moves_a_row(self, **kwargs):
        if self.model is Document and VISIBILITY_FIELD in kwargs and not moved:
            moved.append(True)
            worker = threading.Thread(target=move_late_into_the_filter)
            worker.start()
            worker.join(timeout=WORKER_TIMEOUT_SECONDS)
            assert not worker.is_alive(), "the other connection's UPDATE did not finish"
        return real_update(self, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(models.QuerySet, "update", update_after_the_other_connection_moves_a_row)
        Document.objects.filter(department="Finance").update(visible_to_roles=ADMINISTRATOR_ONLY)

    assert moved == [True]
    assert Document.objects.get(pk=late.pk).department == "Finance"  # the other write committed
    assert assert_every_chunk_carries_its_sources_scope(identified) == ADMINISTRATOR_ONLY
    assert assert_every_chunk_carries_its_sources_scope(late) == BOTH_ROLES


# --- D-144's fifth round: the whole key, expression keys, a locked read-back ----------------
#
# The final reviews found each of these by building a case the wording before them did not
# name, which is why the module now states its guarantees as rules. Each test checks one rule,
# and the case it builds is an example of that rule, not the whole of it.


def test_a_null_key_upsert_under_a_composite_nulls_not_distinct_constraint_is_refused(employee):
    """Rule: an object with a NULL in its key is matched on its whole key.

    ``UNIQUE NULLS NOT DISTINCT (content_hash, title)`` replaces the table's own constraint
    inside this test's transaction. The object has no hash, the target's title, and the pk of
    another hashless row with a different title. Under that constraint it conflicts with the
    target and narrows it. Matched on its pk and its NULL hash alone, the term found the other
    row, the count passed, and the target was left narrowed with wide chunks. Matched on its
    whole key, title included, the term finds nothing, and the upsert is refused and rolled
    back.
    """
    replace_unique_constraints(Document, "UNIQUE NULLS NOT DISTINCT (content_hash, title)")
    target = make_document(employee, roles=BOTH_ROLES, title="The target")
    other = make_document(employee, roles=BOTH_ROLES, title="Another title")
    incoming = Document(
        title=target.title,
        file_type="pdf",
        uploaded_by=employee,
        visible_to_roles=ADMINISTRATOR_ONLY,
    )
    incoming.pk = other.pk

    with pytest.raises(visibility.UpsertCascadeError):
        Document.objects.bulk_create(
            [incoming],
            update_conflicts=True,
            update_fields=[VISIBILITY_FIELD],
            unique_fields=["content_hash", "title"],
        )

    for row in (target, other):
        assert Document.objects.get(pk=row.pk).visible_to_roles == BOTH_ROLES
        assert stamps_of(row) == [BOTH_ROLES, BOTH_ROLES]


def test_an_upsert_given_an_expression_as_a_key_is_refused_before_anything_is_written(employee):
    """Rule: an object whose pk or any ``unique_fields`` value is an expression is refused before
    the INSERT.

    Here the key is a subquery over ``visible_to_roles``. At the INSERT it resolves to the first
    document and narrows it. Evaluated again by the read-back, it finds the second, untouched
    one, so the count passed and the first was left narrowed with wide chunks. Refused before
    the INSERT, nothing is sent to the database at all.
    """
    first = make_document(employee, roles=BOTH_ROLES, content_hash=CONTENT_HASH)
    second = make_document(employee, roles=BOTH_ROLES, content_hash=OTHER_CONTENT_HASH)
    key = RawSQL(
        f"(SELECT content_hash FROM {connection.ops.quote_name(Document._meta.db_table)} "
        "WHERE visible_to_roles = %s::varchar[] AND content_hash IS NOT NULL "
        "ORDER BY content_hash LIMIT 1)",
        [BOTH_ROLES],
    )
    incoming = Document(
        title="Its key computed by the database",
        file_type="pdf",
        uploaded_by=employee,
        content_hash=key,
        visible_to_roles=ADMINISTRATOR_ONLY,
    )

    with CaptureQueriesContext(connection) as queries, pytest.raises(visibility.UpsertCascadeError):
        Document.objects.bulk_create(
            [incoming],
            update_conflicts=True,
            update_fields=[VISIBILITY_FIELD],
            unique_fields=["content_hash"],
        )

    assert queries.captured_queries == []
    for row in (first, second):
        assert Document.objects.get(pk=row.pk).visible_to_roles == BOTH_ROLES
        assert stamps_of(row) == [BOTH_ROLES, BOTH_ROLES]


def test_an_upsert_given_an_expression_as_a_pk_is_refused_before_anything_is_written(source):
    """The same rule for the pk, which a NULL key's term matches on and which can be the key."""
    by_expression = another_instance_of(source, visible_to_roles=ADMINISTRATOR_ONLY)
    by_expression.pk = Value(source.pk, output_field=models.UUIDField())

    with CaptureQueriesContext(connection) as queries, pytest.raises(visibility.UpsertCascadeError):
        type(source).objects.bulk_create(
            [by_expression],
            update_conflicts=True,
            update_fields=[VISIBILITY_FIELD],
            unique_fields=["pk"],
        )

    assert queries.captured_queries == []
    assert assert_every_chunk_carries_its_sources_scope(source) == BOTH_ROLES


LOCK_TIMEOUT_MILLISECONDS = 500


def on_another_connection(work):
    """Run ``work`` on a thread, so on a database connection of its own, and wait for it.

    The thread's connection is closed when it ends, a hang fails the test instead of blocking
    the suite, and anything the thread raised is raised again here.
    """
    raised = []

    def run():
        try:
            work()
        except BaseException as error:  # noqa: BLE001 - re-raised in the test's own thread
            raised.append(error)
        finally:
            connection.close()

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(timeout=WORKER_TIMEOUT_SECONDS)
    assert not worker.is_alive(), "the other connection did not finish"
    if raised:
        raise raised[0]


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_a_row_read_but_not_updated_stays_locked_until_its_chunks_are_re_stamped(
    employee, monkeypatch
):
    """Rule: update()'s read-back is locked.

    ``leaver`` is read, then leaves the filter on another connection before the UPDATE, so the
    UPDATE neither changes nor locks it. Between the read-back and the re-stamp another
    connection tries to narrow it. Unlocked, that write committed with its own cascade, and this
    update's re-stamp then put the chunks back to the scope it had read: the source narrowed,
    its chunks wide. Locked, the write cannot commit until this update has. It waits, and gives
    up after ``LOCK_TIMEOUT_MILLISECONDS``, which is the evidence. Once this update has
    committed, the same write goes through, and its own cascade follows.

    Deterministic. Every step is sequenced by the hooks, nothing depends on timing, and the
    lock timeout only bounds a wait that, with the lock, always happens. Marked like the race
    test above, for the reasons given there.
    """
    kept = make_document(employee, roles=BOTH_ROLES)
    leaver = make_document(employee, roles=BOTH_ROLES)
    Document.objects.filter(pk__in=[kept.pk, leaver.pk]).update(department="Finance")
    real_update = models.QuerySet.update
    real_restamp = visibility.restamp_chunks
    steps = []
    attempts = []

    def leave_the_filter():
        Document.objects.filter(pk=leaver.pk).update(department="Human resources")

    def try_to_narrow_the_leaver():
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT_MILLISECONDS}ms'")
                Document.objects.filter(pk=leaver.pk).update(visible_to_roles=ADMINISTRATOR_ONLY)
            attempts.append("committed")
        except OperationalError:
            attempts.append("waited for the lock")

    def update_after_the_leaver_leaves(self, **kwargs):
        if self.model is Document and VISIBILITY_FIELD in kwargs and "left" not in steps:
            steps.append("left")
            on_another_connection(leave_the_filter)
        return real_update(self, **kwargs)

    def restamp_after_an_attempt_to_narrow(**kwargs):
        if "narrowing attempted" not in steps:
            steps.append("narrowing attempted")
            on_another_connection(try_to_narrow_the_leaver)
        return real_restamp(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(models.QuerySet, "update", update_after_the_leaver_leaves)
        patch.setattr(visibility, "restamp_chunks", restamp_after_an_attempt_to_narrow)
        Document.objects.filter(department="Finance").update(visible_to_roles=EMPLOYEE_ONLY)

    assert steps == ["left", "narrowing attempted"]
    assert attempts == ["waited for the lock"]
    assert assert_every_chunk_carries_its_sources_scope(kept) == EMPLOYEE_ONLY
    assert assert_every_chunk_carries_its_sources_scope(leaver) == BOTH_ROLES
    # The lock went with the commit: the same write now goes through, with its own cascade.
    Document.objects.filter(pk=leaver.pk).update(visible_to_roles=ADMINISTRATOR_ONLY)
    assert assert_every_chunk_carries_its_sources_scope(leaver) == ADMINISTRATOR_ONLY
