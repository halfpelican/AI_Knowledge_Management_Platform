"""FR-08's "Processing failed. Please try again" action (docs/decisions.md D-32).

    Once processing completes an "Indexed" status appears against the document; if
    extraction fails, a "Processing failed. Please try again" action is shown.

The action could not succeed as first built. Ingestion commits the document row on
every 422 path so the source survives a failed step (CLAUDE.md invariant 8), and
that row carried the content hash, so re-sending the same bytes met section 7.2's
duplicate check and was answered 409. D-32 settles both halves:

- a failed ingestion releases its content hash, so it reserves no duplicate slot;
- the retry re-runs ingestion against the original already under MEDIA_ROOT rather
  than re-uploading, so three attempts leave one row and not three.

Worth being plain about the proposal's own flaw here, which D-32 records: FR-08 ties
the action to extraction failing, but a scanned PDF with no text layer fails
identically however many times the same bytes are parsed. The retry can only really
recover an "Indexing failed" — a provider outage. The action is shown in every case
the clause names; only its wording stops promising what identical bytes cannot give.
"""

import logging
import uuid
from pathlib import Path

import pytest
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.base import ContentFile

from apps.api import views
from apps.api.ingestion_slot import ingestion_slot_key, release_ingestion_slot, take_ingestion_slot
from apps.api.views import ALREADY_INDEXED_MESSAGE, NO_STORED_ORIGINAL_MESSAGE
from apps.core.constants import (
    ADMINISTRATOR_ROLE_NAME,
    DOCUMENT_EXTRACTION_FAILED,
    DOCUMENT_INDEXED,
    DOCUMENT_INDEXING_FAILED,
    DOCUMENT_INSUFFICIENT_CONTENT,
    EMPLOYEE_ROLE_NAME,
    MAXIMUM_EMBED_ATTEMPTS,
    SOURCE_TYPES,
)
from apps.documents.deletion import delete_document
from apps.documents.models import ContentChunk, Document, ExtractedContent
from apps.ingestion.documents import reprocess_document
from apps.ingestion.tests.ai_doubles import ScriptedEmbedService, install

UPLOAD_URL = "/api/documents"

pytestmark = pytest.mark.django_db


def post_upload(client, upload_file, **fields):
    body = {"file": upload_file, "title": "Leave Policy 2026", **fields}
    return client.post(UPLOAD_URL, body, format="multipart")


def reprocess(client, doc_id):
    return client.post(f"{UPLOAD_URL}/{doc_id}/reprocess", {}, format="json")


def chunks_for(doc_id):
    return ContentChunk.objects.filter(source_type=SOURCE_TYPES[0], source_id=doc_id)


# --- A failed ingestion reserves no duplicate slot ------------------------------------


def test_a_failed_ingestion_releases_its_content_hash(employee_client, upload):
    response = post_upload(employee_client, upload("no_text.pdf"))

    assert response.status_code == 422
    document = Document.objects.get(pk=response.data["doc_id"])
    assert document.status == DOCUMENT_EXTRACTION_FAILED
    # The row survives, carrying the reason; only the duplicate slot is released.
    assert document.content_hash is None
    assert document.file_path.storage.exists(document.file_path.name)


def test_the_same_file_may_be_uploaded_again_after_a_failure(employee_client, upload):
    """Several failed attempts at one file coexist: Postgres permits many NULLs
    under a unique constraint, which is what makes this possible at all."""
    first = post_upload(employee_client, upload("no_text.pdf"))
    second = post_upload(employee_client, upload("no_text.pdf"))

    assert (first.status_code, second.status_code) == (422, 422)
    assert Document.objects.count() == 2


def test_an_indexed_document_still_occupies_its_hash(employee_client, upload):
    """The release is for failures only. A successful upload must still be caught by
    section 7.2's duplicate rule, or the check would protect nothing."""
    assert post_upload(employee_client, upload("sample.txt")).status_code == 201

    assert post_upload(employee_client, upload("sample.txt")).status_code == 409


# --- The retry re-runs ingestion on the stored original --------------------------------


def test_a_transient_indexing_failure_recovers_on_reprocess(
    monkeypatch, session_client, upload
):
    """The case the retry genuinely helps: the provider was down, and is now back.

    This is the whole point of D-32 — and of the "Indexing failed" status D-28
    restored, since the superseded vocabulary could not tell this apart from a
    document whose text could never be read.
    """
    install(monkeypatch, ScriptedEmbedService(failures=MAXIMUM_EMBED_ATTEMPTS))
    failed = post_upload(session_client.client, upload("sample.txt"))
    assert failed.status_code == 422
    assert failed.data["status"] == DOCUMENT_INDEXING_FAILED
    doc_id = failed.data["doc_id"]

    install(monkeypatch, ScriptedEmbedService(failures=0))  # the provider recovers
    response = reprocess(session_client.client, doc_id)

    assert response.status_code == 201
    assert response.data["status"] == DOCUMENT_INDEXED
    assert chunks_for(doc_id).exists()
    # One row, not two: the retry read the stored original rather than re-uploading.
    assert Document.objects.count() == 1


def test_a_successful_reprocess_restores_the_content_hash(monkeypatch, employee_client, upload):
    """A document that reaches Indexed is protected by the duplicate check exactly
    as one indexed on the first attempt is."""
    install(monkeypatch, ScriptedEmbedService(failures=MAXIMUM_EMBED_ATTEMPTS))
    doc_id = post_upload(employee_client, upload("sample.txt")).data["doc_id"]
    assert Document.objects.get(pk=doc_id).content_hash is None

    install(monkeypatch, ScriptedEmbedService(failures=0))
    assert reprocess(employee_client, doc_id).status_code == 201

    assert Document.objects.get(pk=doc_id).content_hash is not None
    # And the restored hash is doing its job.
    assert post_upload(employee_client, upload("sample.txt")).status_code == 409


def test_reprocess_replaces_the_previous_attempts_text_and_chunks(
    monkeypatch, employee_client, upload
):
    """A reprocess replaces its predecessor rather than adding to it. ContentChunks
    has no database foreign key (D-07), so nothing cascades: the rows are deleted
    explicitly or they accumulate."""
    install(monkeypatch, ScriptedEmbedService(failures=MAXIMUM_EMBED_ATTEMPTS))
    doc_id = post_upload(employee_client, upload("sample.txt")).data["doc_id"]

    install(monkeypatch, ScriptedEmbedService(failures=0))
    assert reprocess(employee_client, doc_id).status_code == 201
    first_pass = set(chunks_for(doc_id).values_list("pk", flat=True))

    Document.objects.filter(pk=doc_id).update(status=DOCUMENT_INDEXING_FAILED)
    assert reprocess(employee_client, doc_id).status_code == 201

    assert ExtractedContent.objects.filter(document_id=doc_id).count() == 1
    assert set(chunks_for(doc_id).values_list("pk", flat=True)).isdisjoint(first_pass)


def test_reprocessing_an_unreadable_file_fails_the_same_way(employee_client, upload):
    """The proposal's own flaw, as a test. A scanned PDF has no text layer, so the
    retry FR-08 asks for cannot change the outcome — it returns the same 422 and the
    same status. The action exists, as the clause requires; what it cannot do is
    make identical bytes parse differently."""
    doc_id = post_upload(employee_client, upload("no_text.pdf")).data["doc_id"]

    response = reprocess(employee_client, doc_id)

    assert response.status_code == 422
    assert response.data["status"] == DOCUMENT_EXTRACTION_FAILED
    assert Document.objects.count() == 1


def test_reprocessing_a_short_document_fails_the_same_way(employee_client):
    from django.core.files.uploadedfile import SimpleUploadedFile

    tiny = SimpleUploadedFile("note.txt", b"Too short to index.", content_type="text/plain")
    doc_id = post_upload(employee_client, tiny).data["doc_id"]

    response = reprocess(employee_client, doc_id)

    assert response.status_code == 422
    assert response.data["status"] == DOCUMENT_INSUFFICIENT_CONTENT


# --- Refusals --------------------------------------------------------------------------


def test_reprocessing_an_indexed_document_is_refused(session_client, upload):
    """Re-indexing healthy content is FR-15's business, not a retry's."""
    doc_id = post_upload(session_client.client, upload("sample.txt")).data["doc_id"]

    response = reprocess(session_client.client, doc_id)

    assert response.status_code == 409


def test_a_document_outside_the_callers_scope_is_not_found(
    administrator_client, employee_client, upload
):
    """404, not 403: a 403 would confirm the id names something real."""
    doc_id = post_upload(
        administrator_client, upload("no_text.pdf"), visible_to_roles=["Administrator"]
    ).data["doc_id"]

    assert reprocess(employee_client, doc_id).status_code == 404


def test_an_anonymous_reprocess_is_unauthorised(api_client, administrator_client, upload):
    doc_id = post_upload(administrator_client, upload("no_text.pdf")).data["doc_id"]

    assert reprocess(api_client, doc_id).status_code == 401


def test_a_role_without_contribute_content_cannot_reprocess(
    employee, employee_client, administrator_client, upload
):
    from apps.accounts.models import RolePermission

    doc_id = post_upload(administrator_client, upload("no_text.pdf")).data["doc_id"]
    RolePermission.objects.filter(
        role=employee.role, permission__permission_name="contribute_content"
    ).delete()

    assert reprocess(employee_client, doc_id).status_code == 403


def test_reprocess_collides_when_an_indexed_copy_now_exists(
    monkeypatch, administrator_client, upload
):
    """Restoring the hash can collide, if the same file was uploaded and indexed
    while this one sat failed. 409 is the truthful answer: an indexed copy exists."""
    install(monkeypatch, ScriptedEmbedService(failures=MAXIMUM_EMBED_ATTEMPTS))
    failed_id = post_upload(administrator_client, upload("sample.txt")).data["doc_id"]

    install(monkeypatch, ScriptedEmbedService(failures=0))
    assert post_upload(administrator_client, upload("sample.txt")).status_code == 201

    response = reprocess(administrator_client, failed_id)

    assert response.status_code == 409
    # The failed document is untouched, not half-reprocessed.
    assert Document.objects.get(pk=failed_id).status == DOCUMENT_INDEXING_FAILED


# --- No stored original: 422 NO_STORED_ORIGINAL_MESSAGE, in JSON, logged (D-75's note) ----------
#
# Each document below is built as a failed upload leaves one: a row, a stored original and a status
# that offers the retry. It is built directly rather than uploaded so that what reaches the view is
# exactly the state under test, whatever extraction would make of the bytes. Each also carries a
# chunk from its earlier attempt, which reprocess_document deletes first thing: that chunk still
# being there afterwards is the evidence the file was checked before reprocess_document ran.

VIEW_LOGGER = "apps.api.views"
STORED_TEXT = b"Harbour lease schedule. Rent is reviewed every second year in March.\n"


def failed_document_with_an_original(uploader, *, name="harbour_lease.txt"):
    document = Document.objects.create(
        title="Harbour lease schedule",
        file_type="txt",
        uploaded_by=uploader,
        visible_to_roles=["Employee", "Administrator"],
        status=DOCUMENT_INDEXING_FAILED,
    )
    document.file_path.save(name, ContentFile(STORED_TEXT), save=True)
    return document


def earlier_attempts_chunk(document):
    return ContentChunk.objects.create(
        source_type=SOURCE_TYPES[0],
        source_id=document.id,
        chunk_index=0,
        chunk_text="From the earlier attempt.",
        embedding=[0.0] * settings.EMBEDDING_DIMENSION,
        embedding_model="stub-embed",
        embedding_dimension=settings.EMBEDDING_DIMENSION,
        visible_to_roles=["Employee", "Administrator"],
    )


def assert_no_stored_original(response, document, chunk):
    assert response.status_code == 422
    assert response["Content-Type"] == "application/json"
    assert response.json() == {"detail": NO_STORED_ORIGINAL_MESSAGE}
    document.refresh_from_db()
    assert document.status == DOCUMENT_INDEXING_FAILED  # nothing was attempted
    assert ContentChunk.objects.filter(pk=chunk.pk).exists()


def the_views_error(caplog):
    [record] = [record for record in caplog.records if record.name == VIEW_LOGGER]
    assert record.levelno == logging.ERROR
    return record


def test_reprocessing_a_document_whose_file_is_gone_from_disk_is_a_422_and_is_logged(
    session_client, employee, caplog, error_log_file
):
    """Until D-75's note this was Django's HTML 500: reprocess_document opened the file with no
    OSError handling. From both roles."""
    document = failed_document_with_an_original(employee)
    chunk = earlier_attempts_chunk(document)
    Path(document.file_path.path).unlink()
    caplog.clear()

    response = reprocess(session_client.client, document.id)

    assert_no_stored_original(response, document, chunk)
    record = the_views_error(caplog)
    assert str(document.id) in record.getMessage()
    assert repr(document.file_path.name) in record.getMessage()
    assert record.exc_info is not None and issubclass(record.exc_info[0], OSError)
    logged = error_log_file.read_text(encoding="utf-8")
    assert str(document.id) in logged and "FileNotFoundError" in logged


def test_reprocessing_a_file_path_outside_the_media_folder_is_a_422_and_is_logged(
    session_client, employee, media_root, caplog, error_log_file
):
    """A ``file_path`` naming a path outside MEDIA_ROOT, which only a script could write, raises
    SuspiciousFileOperation rather than OSError. It is a missing original (D-75's note). The file
    it names exists, so the refusal is the path and not the file's absence, and its bytes are not
    extracted. From both roles."""
    outside = media_root.parent / "outside.txt"
    outside.write_bytes(STORED_TEXT)
    document = failed_document_with_an_original(employee)
    chunk = earlier_attempts_chunk(document)
    Document.objects.filter(pk=document.pk).update(file_path="../outside.txt")
    caplog.clear()

    response = reprocess(session_client.client, document.id)

    assert_no_stored_original(response, document, chunk)
    assert not ExtractedContent.objects.filter(document=document).exists()
    record = the_views_error(caplog)
    assert str(document.id) in record.getMessage()
    assert "'../outside.txt'" in record.getMessage()
    assert record.exc_info is not None and issubclass(record.exc_info[0], SuspiciousFileOperation)
    assert str(document.id) in error_log_file.read_text(encoding="utf-8")


def test_reprocessing_a_document_with_no_stored_original_is_a_422_and_is_logged(
    session_client, employee, caplog, error_log_file
):
    """A blank ``file_path``: no shipped path makes one, and a script can. From both roles."""
    document = Document.objects.create(
        title="Unfiled minutes", file_type="txt", uploaded_by=employee,
        visible_to_roles=["Employee", "Administrator"], status=DOCUMENT_INDEXING_FAILED,
    )
    chunk = earlier_attempts_chunk(document)
    caplog.clear()

    response = reprocess(session_client.client, document.id)

    assert_no_stored_original(response, document, chunk)
    record = the_views_error(caplog)
    assert str(document.id) in record.getMessage() and "stored name ''" in record.getMessage()
    assert str(document.id) in error_log_file.read_text(encoding="utf-8")


# --- A document deleted while it is reprocessed (D-143, D-145) -----------------------------------
#
# FR-15's delete can land after the reprocess's scoped lookup. The route locks the row right after
# that lookup and decides the rest under it (D-145): the status, the stored original, the slot and
# the reprocess. So the one place a deletion can land is between the lookup and the lock, and each
# test runs the real ``delete_document`` there. Every one is the lookup's own 404, word for word.

NOT_FOUND = {"detail": "No Document matches the given query."}


def slot_is_free(user):
    """Whether ``user``'s in-flight ingestion slot (D-85) is free."""
    return cache.get(ingestion_slot_key(user)) is None


def act_after_the_lookup(monkeypatch, act):
    """Run ``act(document)`` right after the route's scoped lookup, before its lock."""
    looked_up = views.get_object_or_404

    def look_up_then_act(*args, **kwargs):
        found = looked_up(*args, **kwargs)
        act(found)
        return found

    monkeypatch.setattr("apps.api.views.get_object_or_404", look_up_then_act)


def count_slot_takes(monkeypatch):
    """How many times the route asks for the caller's slot, counted as it goes."""
    taken = []
    take = views.take_ingestion_slot

    def counted(user):
        taken.append(user)
        return take(user)

    monkeypatch.setattr("apps.api.views.take_ingestion_slot", counted)
    return taken


def assert_the_scoped_404(client, response, document, chunk=None):
    unknown = reprocess(client, uuid.uuid4())
    assert response.status_code == unknown.status_code == 404, response.content
    assert response.json() == unknown.json() == NOT_FOUND
    assert not Document.objects.filter(pk=document.pk).exists()
    assert not ExtractedContent.objects.exists()
    if chunk is not None:
        assert not ContentChunk.objects.filter(pk=chunk.pk).exists()


@pytest.mark.parametrize("file_goes_too", [False, True], ids=["file_still_on_disk", "file_gone"])
def test_reprocessing_a_document_deleted_before_its_lock_is_the_scoped_404_and_takes_no_slot(
    session_client, employee, monkeypatch, file_goes_too
):
    """Nothing of the document is left, nothing was extracted, and no slot was asked for. The
    deletion removes the stored file once it commits; ``file_gone`` does that by hand, since a
    test's transaction never commits. Until D-145 the route's checks read what the scoped lookup
    had read: with the file gone this was the 422 for no stored original, and with the file still
    there the route went on to ``reprocess_document``, whose lock found no row (until D-143 an
    unhandled 500)."""
    document = failed_document_with_an_original(employee)
    chunk = earlier_attempts_chunk(document)
    stored = Path(document.file_path.path)

    def delete(found):
        delete_document(found)
        if file_goes_too:
            stored.unlink()

    act_after_the_lookup(monkeypatch, delete)
    taken = count_slot_takes(monkeypatch)

    response = reprocess(session_client.client, document.id)

    assert taken == []
    assert_the_scoped_404(session_client.client, response, document, chunk)
    assert slot_is_free(session_client.user)


def test_reprocessing_an_indexed_document_deleted_before_its_lock_is_the_scoped_404(
    session_client, employee, monkeypatch
):
    """Until D-145 the status was read from the scoped lookup's copy, and a document it had found
    Indexed was the 409 for one already indexed, though it had gone."""
    document = failed_document_with_an_original(employee)
    Document.objects.filter(pk=document.pk).update(status=DOCUMENT_INDEXED)
    act_after_the_lookup(monkeypatch, delete_document)

    response = reprocess(session_client.client, document.id)

    assert_the_scoped_404(session_client.client, response, document)


def test_reprocessing_a_document_deleted_before_its_lock_while_the_callers_slot_is_held_is_the_404(
    session_client, employee, monkeypatch
):
    """The slot is asked for after the lock and the checks (D-85's order, kept), so a document
    deleted before the lock is the 404 even while another ingestion of the caller's holds the slot.
    Until D-145 it was the 429 for an ingestion in flight. The slot is left with its holder."""
    document = failed_document_with_an_original(employee)
    holder = take_ingestion_slot(session_client.user)
    act_after_the_lookup(monkeypatch, delete_document)

    try:
        response = reprocess(session_client.client, document.id)
        assert cache.get(ingestion_slot_key(session_client.user)) == holder
    finally:
        release_ingestion_slot(session_client.user, holder)

    assert_the_scoped_404(session_client.client, response, document)


def test_the_checks_read_the_row_under_its_lock_not_the_lookups_copy(session_client, employee, monkeypatch):
    """A document that became Indexed after the scoped lookup, by a reprocess that committed in
    between, is the 409 for one already indexed: the status is read from the locked row, as it now
    stands (D-145). Read from the lookup's copy, the route would have reprocessed it again."""
    document = failed_document_with_an_original(employee)
    act_after_the_lookup(
        monkeypatch, lambda found: Document.objects.filter(pk=found.pk).update(status=DOCUMENT_INDEXED)
    )
    taken = count_slot_takes(monkeypatch)

    response = reprocess(session_client.client, document.id)

    assert response.status_code == 409, response.content
    assert response.json() == {"detail": ALREADY_INDEXED_MESSAGE}
    assert taken == []
    assert not ExtractedContent.objects.exists()


def test_a_document_narrowed_out_of_the_callers_scope_before_the_lock_fails_closed(
    session_client, employee, monkeypatch
):
    """The lock reads the document through the caller's scope (D-53, D-145), so a document narrowed
    to Administrators after the scoped lookup and before the lock is the 404 for an Employee, with
    no slot asked for. Its mirror: the Administrator, whom it still admits, reaches the checks under
    the lock, here the 409 for a document already indexed."""
    document = failed_document_with_an_original(employee)
    Document.objects.filter(pk=document.pk).update(status=DOCUMENT_INDEXED)
    act_after_the_lookup(
        monkeypatch,
        lambda found: Document.objects.filter(pk=found.pk).update(visible_to_roles=[ADMINISTRATOR_ROLE_NAME]),
    )
    taken = count_slot_takes(monkeypatch)

    response = reprocess(session_client.client, document.id)

    assert taken == []
    if session_client.role_name == EMPLOYEE_ROLE_NAME:
        unknown = reprocess(session_client.client, uuid.uuid4())
        assert response.status_code == unknown.status_code == 404, response.content
        assert response.json() == unknown.json() == NOT_FOUND
    else:
        assert response.status_code == 409, response.content
        assert response.json() == {"detail": ALREADY_INDEXED_MESSAGE}
    assert Document.objects.filter(pk=document.pk).exists()
