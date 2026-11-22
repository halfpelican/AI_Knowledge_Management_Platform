"""FR-10's routes (D-104, D-105): classify now, confirm or edit the classification, accept or remove a
tag, confirm or reject a proposed tag (D-128: in Project, Process or Topic; a proposed topic until
then); the detail's ``classification`` and ``tag_details``; and the ``classification`` the upload's
and the reprocess's 201 bodies carry.

Each route: a session; the document resolved through the caller's scope FIRST, so an unknown id and
one outside the scope are the same 404 with the same body (D-46); then ``contribute_content``, held
by both roles (D-105), so the 403 is proven by taking it away, as test_document_upload.py does;
never a body that says more than the 404 would. Every route is exercised from both roles through
``session_client``.

No live provider: the stub's ``classify_document`` answers from the scheme (apps/ai/testing.py),
and a test that needs a particular reply sets the stub's ``classification``.
"""

import uuid

import pytest
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import RolePermission
from apps.ai.base import ProviderUnavailable
from apps.ai.testing import STUB_CHAT_MODEL, STUB_CONFIDENCE
from apps.api.ingestion_slot import ingestion_slot_key, take_ingestion_slot
from apps.api.views import (
    CLASSIFICATION_UNAVAILABLE_MESSAGE,
    INGESTION_IN_FLIGHT_CODE,
    INGESTION_IN_FLIGHT_MESSAGE,
    INSUFFICIENT_TEXT_MESSAGE,
)
from apps.core.constants import (
    ADMINISTRATOR_ROLE_NAME,
    AI_APPLIED,
    ASSIGNMENT_APPLIED,
    ASSIGNMENT_CONFIRMED,
    ASSIGNMENT_DISCARDED,
    ASSIGNMENT_PROVISIONAL,
    CONTRIBUTE_CONTENT_PERMISSION,
    DOCUMENT_INDEXED,
    DOCUMENT_TYPES,
    EMPLOYEE_ROLE_NAME,
    INGESTION_THROTTLE_RATE,
    MAXIMUM_EMBED_ATTEMPTS,
    MAXIMUM_PROPOSED_TAG_LENGTH,
    PROCESS_DIMENSION,
    PROJECT_DIMENSION,
    SOURCE_TYPES,
    TOPIC_DIMENSION,
)
from apps.core.models import NAME_MAX_LENGTH
from apps.documents.classification import classify_document_now, confirm_classification
from apps.documents.deletion import delete_document
from apps.documents.models import (
    ContentChunk,
    ContentTag,
    Department,
    Document,
    DocumentAnalysis,
    ExtractedContent,
    Tag,
)
from apps.documents.tests.classification_builders import (
    ABOVE_THRESHOLD,
    BELOW_THRESHOLD,
    POLICY,
    REPORT,
    classification,
)
from apps.ingestion.tests.ai_doubles import ScriptedEmbedService, install

pytestmark = pytest.mark.django_db

DOCUMENTS_URL = "/api/documents"
DOCUMENT_SOURCE_TYPE = SOURCE_TYPES[0]
BOTH_ROLES = [EMPLOYEE_ROLE_NAME, ADMINISTRATOR_ROLE_NAME]
NOT_FOUND_BODY = {"detail": "No Document matches the given query."}
FORBIDDEN_BODY = {
    "detail": f"Your role does not hold the '{CONTRIBUTE_CONTENT_PERMISSION}' permission."
}
TEXT = "Employees may request annual leave in writing. Approval rests with the manager."
CLASSIFICATION_KEYS = {
    "doc_type", "doc_type_outcome", "department_outcome", "machine_doc_type",
    "machine_doc_type_confidence", "machine_department", "machine_department_confidence",
    "user_edited", "proposed_tags", "classified_at", "model", "input_truncated",
    # D-119 finding 10: whose department it is ("user", "ai" or null).
    "department_applied_by",
    # D-139: FR-10's document summary. ``summary_model`` and ``summarised_at`` are not exposed.
    "summary", "key_points", "summary_truncated",
}
TAG_DETAIL_KEYS = {
    "content_tag_id", "dimension", "name", "applied_by", "confirmed", "provisional", "confidence",
}
# D-85's in-flight 429, which the classify route answers since D-139's further choices.
IN_FLIGHT_BODY = {"detail": INGESTION_IN_FLIGHT_MESSAGE, "code": INGESTION_IN_FLIGHT_CODE}
# What ``left_behind`` reports for a document of which no row is left.
NOTHING_LEFT = {
    "document": False, "extracted content": False, "analysis": False, "chunks": False,
    "tag links": False,
}


# --- Helpers -----------------------------------------------------------------------------------


def make_document(user, *, title="Leave policy", roles=None, department="People", text=TEXT):
    document = Document.objects.create(
        title=title, file_type="txt", uploaded_by=user, status=DOCUMENT_INDEXED,
        department=department, visible_to_roles=BOTH_ROLES if roles is None else roles,
    )
    if text is not None:
        ExtractedContent.objects.create(document=document, extracted_text=text)
    return document


def classify(client, doc_id):
    return client.post(f"{DOCUMENTS_URL}/{doc_id}/classify", {}, format="json")


def confirm(client, doc_id, **body):
    return client.post(f"{DOCUMENTS_URL}/{doc_id}/classification", body, format="json")


def accept_tag(client, doc_id, link_id):
    return client.post(f"{DOCUMENTS_URL}/{doc_id}/tags/{link_id}/confirm", {}, format="json")


def remove_tag(client, doc_id, link_id):
    return client.delete(f"{DOCUMENTS_URL}/{doc_id}/tags/{link_id}")


def confirm_proposal(client, doc_id, value="budget planning", dimension=TOPIC_DIMENSION):
    return client.post(
        f"{DOCUMENTS_URL}/{doc_id}/proposed-tags/confirm",
        {"dimension": dimension, "value": value}, format="json",
    )


def reject_proposal(client, doc_id, value="budget planning", dimension=TOPIC_DIMENSION):
    return client.post(
        f"{DOCUMENTS_URL}/{doc_id}/proposed-tags/reject",
        {"dimension": dimension, "value": value}, format="json",
    )


def detail(client, doc_id):
    return client.get(f"{DOCUMENTS_URL}/{doc_id}")


def revoke_contribute(user):
    RolePermission.objects.filter(
        role=user.role, permission__permission_name=CONTRIBUTE_CONTENT_PERMISSION
    ).delete()


def links_of(document):
    return ContentTag.objects.filter(source_type=DOCUMENT_SOURCE_TYPE, source_id=document.pk)


def outage(title, text, scheme):
    raise ProviderUnavailable("stub outage")


def another_tab(user):
    """A second session for the same user: what a second browser tab or a script would hold."""
    client = APIClient()
    client.force_login(user)
    return client


def slot_is_free(user):
    """Whether ``user``'s in-flight ingestion slot (D-85) is free."""
    return cache.get(ingestion_slot_key(user)) is None


def give_chunk(document):
    """One embedded passage of ``document``, so a deletion has a chunk to remove."""
    return ContentChunk.objects.create(
        source_type=DOCUMENT_SOURCE_TYPE, source_id=document.pk, chunk_index=0, chunk_text=TEXT,
        embedding=[0.0] * settings.EMBEDDING_DIMENSION, embedding_model="stub-embed",
        embedding_dimension=settings.EMBEDDING_DIMENSION,
    )


def left_behind(doc_id):
    """Which rows of document ``doc_id`` still exist: the document, what cascades from it, and the
    chunks and tag links that name it by ``source_id`` with no foreign key (D-07)."""
    return {
        "document": Document.objects.filter(pk=doc_id).exists(),
        "extracted content": ExtractedContent.objects.filter(document_id=doc_id).exists(),
        "analysis": DocumentAnalysis.objects.filter(document_id=doc_id).exists(),
        "chunks": ContentChunk.objects.filter(
            source_type=DOCUMENT_SOURCE_TYPE, source_id=doc_id
        ).exists(),
        "tag links": ContentTag.objects.filter(
            source_type=DOCUMENT_SOURCE_TYPE, source_id=doc_id
        ).exists(),
    }


def deleted_while_classifying(document, reply):
    """A stub classification callable: FR-15's own delete path (``delete_document``) removes
    ``document`` while its classification runs, as a concurrent delete would while the provider
    requests are in flight, and only then does ``reply`` arrive."""

    def classify(title, text, scheme):
        delete_document(document)
        return reply

    return classify


# Every route, sent the cheapest request it accepts, for the tests that only need to reach it.
ROUTES = {
    "POST classify": lambda client, doc_id, link_id: classify(client, doc_id),
    "POST classification": lambda client, doc_id, link_id: confirm(client, doc_id),
    "POST tag confirm": lambda client, doc_id, link_id: accept_tag(client, doc_id, link_id),
    "DELETE tag": lambda client, doc_id, link_id: remove_tag(client, doc_id, link_id),
    "POST proposed-tags/confirm": lambda client, doc_id, link_id: confirm_proposal(client, doc_id),
    "POST proposed-tags/reject": lambda client, doc_id, link_id: reject_proposal(client, doc_id),
    # A person applies a tag (D-105's dated note of 10 November 2026, night): the same guards.
    "POST tags": lambda client, doc_id, link_id: client.post(
        f"{DOCUMENTS_URL}/{doc_id}/tags", {"dimension": TOPIC_DIMENSION, "tag_name": "night shifts"},
        format="json",
    ),
}


# --- POST /api/documents/{id}/classify ---------------------------------------------------------


def test_classify_returns_the_classification_and_the_tag_details(session_client):
    document = make_document(session_client.user)
    tag = Tag.objects.create(tag_name="bridge maintenance", dimension=PROJECT_DIMENSION)
    Department.objects.create(name="People")  # the list is the scheme's departments (D-129)

    response = classify(session_client.client, document.id)

    assert response.status_code == 200, response.content
    body = response.json()
    assert set(body) == {"classification", "tag_details", "department"}
    # The suggestion equals the document's own department, so nothing was written and it stands.
    assert body["department"] == "People"
    result = body["classification"]
    assert set(result) == CLASSIFICATION_KEYS
    assert (result["doc_type"], result["doc_type_outcome"]) == (POLICY, ASSIGNMENT_APPLIED)
    assert result["machine_doc_type"] == POLICY
    assert result["machine_doc_type_confidence"] == STUB_CONFIDENCE
    assert isinstance(result["machine_doc_type_confidence"], float)  # a number, not a string
    # The document's own department is listed, so in its scheme, and the stub's suggestion of it is
    # applied.
    assert (result["machine_department"], result["department_outcome"]) == ("People", ASSIGNMENT_APPLIED)
    assert result["machine_department_confidence"] == STUB_CONFIDENCE
    assert result["user_edited"] is False
    assert result["proposed_tags"] == []
    assert result["model"] == STUB_CHAT_MODEL
    assert result["input_truncated"] is False
    assert result["classified_at"]
    [entry] = body["tag_details"]
    assert set(entry) == TAG_DETAIL_KEYS
    assert (entry["dimension"], entry["name"]) == (PROJECT_DIMENSION, "bridge maintenance")
    assert (entry["applied_by"], entry["confirmed"], entry["provisional"]) == (AI_APPLIED, False, False)
    assert entry["confidence"] == STUB_CONFIDENCE
    assert uuid.UUID(entry["content_tag_id"]) == links_of(document).get().pk
    assert links_of(document).get().tag == tag


def test_classify_replies_with_the_department_the_machine_filled(session_client):
    """A blank department is filled by an applied in-scheme suggestion (D-105's note of 10
    November), and the reply carries it, re-read from the row, so the page need not reload."""
    # "Finance" is in the scheme because it is listed, vocabulary (D-129), and it is the scheme's only
    # department, so it is what the stub suggests, at STUB_CONFIDENCE.
    Department.objects.create(name="Finance")
    document = make_document(session_client.user, department="")

    response = classify(session_client.client, document.id)

    assert response.status_code == 200, response.content
    body = response.json()
    result = body["classification"]
    assert (result["machine_department"], result["department_outcome"]) == ("Finance", ASSIGNMENT_APPLIED)
    assert body["department"] == "Finance"
    document.refresh_from_db()
    assert document.department == "Finance"


def test_classify_keeps_a_different_department_and_replies_with_it(session_client):
    """A department already on the document is not the machine's to replace: the suggestion is
    held as provisional, and the reply's department is the one stored, not the suggestion."""
    # The scheme is ("Finance", "People"), both listed (D-129), sorted, so the stub suggests "Finance".
    Department.objects.create(name="Finance")
    Department.objects.create(name="People")
    document = make_document(session_client.user, department="People")

    response = classify(session_client.client, document.id)

    assert response.status_code == 200, response.content
    body = response.json()
    result = body["classification"]
    assert (result["machine_department"], result["department_outcome"]) == ("Finance", ASSIGNMENT_PROVISIONAL)
    assert body["department"] == "People"
    document.refresh_from_db()
    assert document.department == "People"


def test_classify_without_extracted_text_is_422(session_client, stub_ai_service):
    document = make_document(session_client.user, text=None)

    response = classify(session_client.client, document.id)

    assert response.status_code == 422
    assert response.json() == {"detail": INSUFFICIENT_TEXT_MESSAGE}
    assert stub_ai_service.classify_calls == []
    assert not DocumentAnalysis.objects.exists()


def test_classify_during_a_provider_outage_is_503_and_writes_nothing(session_client, stub_ai_service):
    document = make_document(session_client.user)
    stub_ai_service.classification = outage

    response = classify(session_client.client, document.id)

    assert response.status_code == 503
    assert response.json() == {"detail": CLASSIFICATION_UNAVAILABLE_MESSAGE}
    assert not DocumentAnalysis.objects.exists()


def test_classify_twice_updates_the_one_analysis(session_client):
    document = make_document(session_client.user)
    first = classify(session_client.client, document.id).json()["classification"]
    second = classify(session_client.client, document.id).json()["classification"]
    assert DocumentAnalysis.objects.filter(document=document).count() == 1
    assert second["classified_at"] >= first["classified_at"]


def test_classify_is_throttled_in_the_ingestion_scope(session_client):
    """D-79's one budget: a classify of nothing is a 404 that still spends it, and past the rate
    both classify and the upload answer 429."""
    client = session_client.client
    limit = int(INGESTION_THROTTLE_RATE.split("/")[0])
    for _ in range(limit):
        assert classify(client, uuid.uuid4()).status_code == 404
    assert classify(client, uuid.uuid4()).status_code == 429
    assert client.post(DOCUMENTS_URL, {"title": "No file"}, format="multipart").status_code == 429


# --- A document deleted while it is classified (the review of 21 November 2026, item 1) -----------


def test_a_document_deleted_while_its_classification_runs_is_the_scoped_404_and_leaves_nothing(
    session_client, stub_ai_service
):
    """FR-15's delete runs while the provider requests are in flight (the stub's callable stands in
    for them), and then a reply arrives that would link an in-scheme tag. ``apply_classification``
    finds no document and raises ``NotOnThisDocument``; the route answers the scoped lookup's 404,
    word for word, where it answered an unhandled 500. Nothing of the document is left behind, and
    the slot the route took is free again."""
    user = session_client.user
    document = make_document(user)
    give_chunk(document)
    Tag.objects.create(tag_name="bridge maintenance", dimension=PROJECT_DIMENSION)
    # A first classification, so the document has an analysis row and an AI link to lose.
    assert classify(session_client.client, document.id).status_code == 200
    assert set(left_behind(document.pk).values()) == {True}  # each row is there to be removed
    stub_ai_service.classification = deleted_while_classifying(
        document,
        classification(
            department="People", tags=[(PROJECT_DIMENSION, "bridge maintenance", ABOVE_THRESHOLD)]
        ),
    )

    response = classify(session_client.client, document.id)

    assert response.status_code == 404, response.content
    assert response.json() == NOT_FOUND_BODY
    assert len(stub_ai_service.classify_calls) == 2  # the deletion happened inside the second run
    assert left_behind(document.pk) == NOTHING_LEFT
    assert slot_is_free(user)


def test_a_document_deleted_after_its_classification_and_before_the_reply_is_the_same_404(
    session_client, monkeypatch
):
    """The other window: the classification has committed, and the document is deleted before the
    route re-reads its department. The same 404, word for word, and nothing left behind."""
    user = session_client.user
    document = make_document(user)
    give_chunk(document)
    seen = {}

    def classify_then_delete(target):
        analysis = classify_document_now(target)
        seen["classified"] = DocumentAnalysis.objects.filter(document_id=target.pk).exists()
        delete_document(target)
        return analysis

    monkeypatch.setattr("apps.api.views.classify_document_now", classify_then_delete)

    response = classify(session_client.client, document.id)

    assert seen["classified"] is True  # the run had written its analysis before the deletion
    assert response.status_code == 404, response.content
    assert response.json() == NOT_FOUND_BODY
    assert left_behind(document.pk) == NOTHING_LEFT
    assert slot_is_free(user)


# --- The in-flight ingestion slot (D-85; D-139's further choices, 21 November 2026) ---------------
#
# Benjamin's decision of 21 November 2026 reverses D-105's "no in-flight slot" for the classify
# route: it takes the slot upload, meeting ingest and reprocess take, after its 404 and its 403, as
# reprocess does, and releases it in ``finally``. apps/api/tests/test_ingestion_in_flight.py tests
# the three ingestion routes; these test the fourth.


def test_a_classify_while_the_users_slot_is_held_is_429_at_once_and_calls_no_provider(
    session_client, stub_ai_service
):
    """The slot is held as an upload, a meeting ingest or a reprocess of this user's holds it. A
    classify is answered at once with the in-flight 429: no ``Retry-After``, no provider call,
    nothing written, and the holder's slot untouched. A document with no text gets that 429 too,
    because the 422 is decided inside the slot."""
    user = session_client.user
    document = make_document(user)
    no_text = make_document(user, title="Scanned form", text=None)
    token = take_ingestion_slot(user)
    assert token is not None

    responses = [classify(session_client.client, doc.id) for doc in (document, no_text)]

    for response in responses:
        assert response.status_code == 429, response.content
        assert response.json() == IN_FLIGHT_BODY
        assert "Retry-After" not in response
    assert stub_ai_service.classify_calls == []
    assert not DocumentAnalysis.objects.exists()
    assert cache.get(ingestion_slot_key(user)) == token


def test_a_classify_refused_with_404_or_403_is_so_refused_while_the_slot_is_held(
    session_client, stub_ai_service
):
    """The slot is taken after the scoped lookup and the permission check, so while it is held an
    unknown id is still the 404 and a role without ``contribute_content`` still the 403, never the
    429."""
    user = session_client.user
    document = make_document(user)
    take_ingestion_slot(user)

    unknown = classify(session_client.client, uuid.uuid4())
    revoke_contribute(user)
    forbidden = classify(session_client.client, document.id)

    assert (unknown.status_code, unknown.json()) == (404, NOT_FOUND_BODY)
    assert (forbidden.status_code, forbidden.json()) == (403, FORBIDDEN_BODY)
    assert stub_ai_service.classify_calls == []


def test_a_classify_holds_the_slot_while_its_provider_requests_run(
    session_client, stub_ai_service, upload
):
    """Taken before the provider is called and released only after it answers. While a classify of
    this user's waits on the provider, a second classify and an upload from another tab of the same
    user are each the in-flight 429, and neither reaches the provider or stores anything."""
    user = session_client.user
    first = make_document(user, title="First policy")
    second = make_document(user, title="Second policy")
    second_tab = another_tab(user)
    seen = {}

    def while_classifying(title, text, scheme):
        if title == "First policy":
            seen["held"] = not slot_is_free(user)
            seen["classify"] = classify(second_tab, second.id)
            seen["upload"] = second_tab.post(
                DOCUMENTS_URL, {"file": upload("sample.docx"), "title": "Sent meanwhile"},
                format="multipart",
            )
            seen["calls"] = len(stub_ai_service.classify_calls)
        return classification(department="People")

    stub_ai_service.classification = while_classifying

    response = classify(session_client.client, first.id)

    assert response.status_code == 200, response.content
    assert seen["held"] is True
    for name in ("classify", "upload"):
        assert seen[name].status_code == 429, (name, seen[name].content)
        assert seen[name].json() == IN_FLIGHT_BODY
    assert seen["calls"] == 1  # the first classify's own call: neither refusal reached the provider
    assert len(stub_ai_service.classify_calls) == 1
    assert not DocumentAnalysis.objects.filter(document=second).exists()
    assert not Document.objects.filter(title="Sent meanwhile").exists()
    assert slot_is_free(user)


@pytest.mark.parametrize("answer", [200, 422, 503, 404], ids=["200", "422", "503", "404"])
def test_the_slot_is_free_again_after_each_answer_the_classification_gives(
    session_client, stub_ai_service, answer
):
    """Released in ``finally``: after a classification, after no extracted text, after the provider
    failing, and after the 404 of a document deleted while it was classified. Then this user's next
    classify is answered on its merits, not with the in-flight 429."""
    user = session_client.user
    document = make_document(user, text=None if answer == 422 else TEXT)
    if answer == 503:
        stub_ai_service.classification = outage
    elif answer == 404:
        stub_ai_service.classification = deleted_while_classifying(
            document, classification(department="People")
        )

    response = classify(session_client.client, document.id)

    assert response.status_code == answer, response.content
    assert slot_is_free(user)
    stub_ai_service.classification = None
    another = make_document(user, title="Purchasing policy")
    assert classify(session_client.client, another.id).status_code == 200


def test_this_users_slot_does_not_hold_another_users_classify(
    session_client, employee, administrator, stub_ai_service
):
    """The slot is per user (D-85): while this user's is held, the other role's user classifies a
    document they can see and is answered 200, and this user's slot is left as it was."""
    user = session_client.user
    other = administrator if user == employee else employee
    document = make_document(user)  # both roles read it
    mine = take_ingestion_slot(user)
    assert mine is not None

    response = classify(another_tab(other), document.id)

    assert response.status_code == 200, response.content
    assert len(stub_ai_service.classify_calls) == 1
    assert cache.get(ingestion_slot_key(user)) == mine
    assert slot_is_free(other)


# --- 404 before 403, on every route -----------------------------------------------------------


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_an_unknown_document_is_404_on_every_route(session_client, route):
    response = ROUTES[route](session_client.client, uuid.uuid4(), uuid.uuid4())
    assert response.status_code == 404, (route, response.content)
    assert response.json() == NOT_FOUND_BODY


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_an_employee_reaching_an_administrator_only_document_gets_the_same_404_with_or_without_the_permission(
    employee, employee_client, administrator, stub_ai_service, route
):
    restricted = make_document(administrator, title="Board pack", roles=[ADMINISTRATOR_ROLE_NAME])
    tag = Tag.objects.create(tag_name="succession planning", dimension=PROJECT_DIMENSION)
    link = ContentTag.objects.create(
        tag=tag, source_type=DOCUMENT_SOURCE_TYPE, source_id=restricted.pk, applied_by=AI_APPLIED,
    )

    with_permission = ROUTES[route](employee_client, restricted.id, link.id)
    revoke_contribute(employee)
    without_permission = ROUTES[route](employee_client, restricted.id, link.id)

    for response in (with_permission, without_permission):
        assert response.status_code == 404, (route, response.content)
        assert response.json() == NOT_FOUND_BODY
        assert b"Board pack" not in response.content and b"succession" not in response.content
    assert stub_ai_service.classify_calls == []
    assert not DocumentAnalysis.objects.exists()
    assert links_of(restricted).count() == 1


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_a_role_without_contribute_content_is_403_on_a_document_it_can_see(
    session_client, stub_ai_service, route
):
    document = make_document(session_client.user)
    tag = Tag.objects.create(tag_name="bridge maintenance", dimension=PROJECT_DIMENSION)
    link = ContentTag.objects.create(
        tag=tag, source_type=DOCUMENT_SOURCE_TYPE, source_id=document.pk, applied_by=AI_APPLIED,
    )
    revoke_contribute(session_client.user)

    response = ROUTES[route](session_client.client, document.id, link.id)

    assert response.status_code == 403, (route, response.content)
    assert response.json() == FORBIDDEN_BODY
    assert stub_ai_service.classify_calls == []
    assert links_of(document).count() == 1


# --- POST /api/documents/{id}/classification ---------------------------------------------------


def test_confirming_as_it_stands_applies_a_provisional_type_and_marks_both_confirmed(
    session_client, stub_ai_service
):
    # "Finance" is in the scheme because it is listed (D-129); the document being classified starts
    # with no department, so writing it is visible.
    Department.objects.create(name="Finance")
    document = make_document(session_client.user, department="")
    stub_ai_service.classification = classification(
        doc_type=POLICY, type_confidence=BELOW_THRESHOLD,
        department="Finance", department_confidence=BELOW_THRESHOLD,
    )
    held = classify(session_client.client, document.id).json()["classification"]
    assert (held["doc_type"], held["doc_type_outcome"]) == (None, ASSIGNMENT_PROVISIONAL)
    assert held["department_outcome"] == ASSIGNMENT_PROVISIONAL
    document.refresh_from_db()
    assert document.department == ""  # held, not written

    response = confirm(session_client.client, document.id)

    assert response.status_code == 200, response.content
    body = response.json()
    assert set(body) == {"classification", "department"}
    # The effective department after the confirm, so the client need not infer it.
    assert body["department"] == "Finance"
    result = body["classification"]
    assert (result["doc_type"], result["doc_type_outcome"]) == (POLICY, ASSIGNMENT_CONFIRMED)
    assert result["department_outcome"] == ASSIGNMENT_CONFIRMED
    assert result["user_edited"] is True
    document.refresh_from_db()
    assert document.department == "Finance"


def test_an_edited_type_and_department_are_written_and_the_machine_values_kept(session_client):
    document = make_document(session_client.user)
    Department.objects.create(name="People")  # listed, so the stub suggests it (D-129)
    classify(session_client.client, document.id)

    response = confirm(session_client.client, document.id, doc_type=REPORT, department="Operations")

    assert response.status_code == 200, response.content
    assert response.json()["department"] == "Operations"  # the edited value, as now stored
    result = response.json()["classification"]
    assert (result["doc_type"], result["machine_doc_type"]) == (REPORT, POLICY)
    assert (result["doc_type_outcome"], result["department_outcome"]) == (ASSIGNMENT_CONFIRMED, ASSIGNMENT_CONFIRMED)
    assert result["machine_department"] == "People"
    assert detail(session_client.client, document.id).json()["department"] == "Operations"


def test_a_blank_department_is_written_blank(session_client):
    document = make_document(session_client.user)
    classify(session_client.client, document.id)
    response = confirm(session_client.client, document.id, department="")
    assert response.status_code == 200, response.content
    assert detail(session_client.client, document.id).json()["department"] == ""


def test_a_type_outside_the_fixed_list_is_400_keyed_on_doc_type(session_client):
    document = make_document(session_client.user)
    classify(session_client.client, document.id)

    response = confirm(session_client.client, document.id, doc_type="Memo")

    assert response.status_code == 400
    assert set(response.json()) == {"doc_type"}
    analysis = DocumentAnalysis.objects.get(document=document)
    assert (analysis.doc_type, analysis.user_edited) == (POLICY, False)


def test_an_over_long_department_is_400_keyed_on_department(session_client):
    document = make_document(session_client.user)
    classify(session_client.client, document.id)
    response = confirm(session_client.client, document.id, department="x" * (NAME_MAX_LENGTH + 1))
    assert response.status_code == 400
    assert set(response.json()) == {"department"}


def test_confirming_a_document_never_classified_is_the_same_404(session_client):
    document = make_document(session_client.user)
    response = confirm(session_client.client, document.id, doc_type=POLICY)
    assert response.status_code == 404
    assert response.json() == NOT_FOUND_BODY


# --- A document deleted while its classification is confirmed (D-143) ---------------------------
#
# The classify route's two windows are tested above. The confirm route has the same two: FR-15's
# delete can land after the scoped lookup and before the confirm locks the row, or after the confirm
# commits and before the route re-reads the department. Each is the scoped lookup's 404, word for
# word: the answer an id naming no document gets. The second answered an unhandled 500 until D-143.


def test_a_document_deleted_before_its_classification_is_confirmed_is_the_scoped_404(
    session_client, monkeypatch
):
    """The first window. ``confirm_classification`` finds no document under its lock and raises
    ``NotOnThisDocument``, which the route has always mapped; nothing is written."""
    document = make_document(session_client.user)
    give_chunk(document)
    assert classify(session_client.client, document.id).status_code == 200

    def delete_then_confirm(target, **edits):
        delete_document(target)
        return confirm_classification(target, **edits)

    monkeypatch.setattr("apps.api.views.confirm_classification", delete_then_confirm)

    response = confirm(session_client.client, document.id, department="Operations")
    unknown = confirm(session_client.client, uuid.uuid4(), department="Operations")

    assert response.status_code == unknown.status_code == 404, response.content
    assert response.json() == unknown.json() == NOT_FOUND_BODY
    assert left_behind(document.pk) == NOTHING_LEFT


def test_a_document_deleted_after_its_classification_is_confirmed_and_before_the_reply_is_the_same_404(
    session_client, monkeypatch
):
    """The second window (D-143). The confirm has committed its edit, and the document is deleted
    before the route re-reads its department. The same 404, word for word, where the re-read's
    ``Document.DoesNotExist`` went unhandled and the caller got a 500."""
    document = make_document(session_client.user)
    give_chunk(document)
    assert classify(session_client.client, document.id).status_code == 200
    seen = {}

    def confirm_then_delete(target, **edits):
        analysis = confirm_classification(target, **edits)
        seen["department"] = Document.objects.get(pk=target.pk).department
        delete_document(target)
        return analysis

    monkeypatch.setattr("apps.api.views.confirm_classification", confirm_then_delete)

    response = confirm(session_client.client, document.id, department="Operations")
    unknown = confirm(session_client.client, uuid.uuid4(), department="Operations")

    assert seen["department"] == "Operations"  # the confirm had written its edit before the deletion
    assert response.status_code == unknown.status_code == 404, response.content
    assert response.json() == unknown.json() == NOT_FOUND_BODY
    assert left_behind(document.pk) == NOTHING_LEFT


# --- Tags: accept or remove in a single action -------------------------------------------------


@pytest.fixture
def held_link(session_client, stub_ai_service):
    """A document with one provisional AI link in Project, written by the classify route."""
    document = make_document(session_client.user)
    Tag.objects.create(tag_name="bridge maintenance", dimension=PROJECT_DIMENSION)
    stub_ai_service.classification = classification(
        department="People", tags=[(PROJECT_DIMENSION, "bridge maintenance", BELOW_THRESHOLD)]
    )
    body = classify(session_client.client, document.id).json()
    [entry] = body["tag_details"]
    assert entry["provisional"] is True
    stub_ai_service.classification = None
    return document, links_of(document).get()


def test_accepting_a_held_tag_returns_the_entry_confirmed_with_its_provenance(session_client, held_link):
    document, link = held_link

    response = accept_tag(session_client.client, document.id, link.id)

    assert response.status_code == 200, response.content
    entry = response.json()
    assert set(entry) == TAG_DETAIL_KEYS
    assert entry["content_tag_id"] == str(link.id)
    assert (entry["confirmed"], entry["provisional"], entry["applied_by"]) == (True, False, AI_APPLIED)
    assert entry["confidence"] == BELOW_THRESHOLD
    assert detail(session_client.client, document.id).json()["tags"]["project"] == ["bridge maintenance"]


def test_removing_a_tag_is_204_and_the_vocabulary_stays(session_client, held_link):
    """The held AI link is kept, marked removed, beside the machine's assignment, and is in no read
    (D-105's dated note of 10 November 2026, night; until then the row was deleted)."""
    document, link = held_link

    response = remove_tag(session_client.client, document.id, link.id)

    assert response.status_code == 204
    assert not response.content
    kept = links_of(document).get()
    assert (kept.pk, kept.removed, kept.provisional) == (link.pk, True, True)
    assert Tag.objects.filter(tag_name="bridge maintenance").exists()
    assert detail(session_client.client, document.id).json()["tag_details"] == []


def test_a_link_on_another_document_is_404_for_accept_and_remove(session_client, held_link):
    document, link = held_link
    other = make_document(session_client.user, title="Another document")

    for response in (accept_tag(session_client.client, other.id, link.id),
                     remove_tag(session_client.client, other.id, link.id)):
        assert response.status_code == 404
        assert response.json() == NOT_FOUND_BODY
    link.refresh_from_db()
    assert (link.confirmed, link.provisional) == (False, True)


def test_an_unknown_link_id_is_404_for_accept_and_remove(session_client, held_link):
    document, _ = held_link
    for response in (accept_tag(session_client.client, document.id, uuid.uuid4()),
                     remove_tag(session_client.client, document.id, uuid.uuid4())):
        assert response.status_code == 404
        assert response.json() == NOT_FOUND_BODY
    assert links_of(document).count() == 1


# --- Proposed tags (D-128; proposed topics until then) -----------------------------------------

PROPOSAL = {"dimension": TOPIC_DIMENSION, "value": "budget planning", "confidence": BELOW_THRESHOLD}


@pytest.fixture
def proposed(session_client, stub_ai_service):
    """A document whose classification held the out-of-scheme Topic "budget planning", here below the
    threshold (D-129: a Topic outside the scheme is held at any confidence)."""
    document = make_document(session_client.user)
    stub_ai_service.classification = classification(
        department="People", tags=[(TOPIC_DIMENSION, "Budget  Planning", BELOW_THRESHOLD)]
    )
    body = classify(session_client.client, document.id).json()
    assert body["classification"]["proposed_tags"] == [PROPOSAL]
    assert body["tag_details"] == []
    stub_ai_service.classification = None
    return document


def test_confirming_a_proposed_topic_creates_the_tag_and_the_confirmed_link(session_client, proposed):
    response = confirm_proposal(session_client.client, proposed.id, "Budget Planning")

    assert response.status_code == 200, response.content
    body = response.json()
    assert set(body) == {"classification", "tag_details"}
    assert body["classification"]["proposed_tags"] == []
    [entry] = body["tag_details"]
    assert (entry["dimension"], entry["name"]) == (TOPIC_DIMENSION, "budget planning")
    assert (entry["applied_by"], entry["confirmed"], entry["provisional"]) == (AI_APPLIED, True, False)
    assert entry["confidence"] == BELOW_THRESHOLD
    assert Tag.objects.filter(tag_name="budget planning", dimension=TOPIC_DIMENSION, active=True).exists()
    assert detail(session_client.client, proposed.id).json()["tags"]["topic"] == ["budget planning"]


def test_rejecting_a_proposed_topic_drops_it_and_creates_nothing(session_client, proposed):
    response = reject_proposal(session_client.client, proposed.id, "budget planning")

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["classification"]["proposed_tags"] == []
    assert body["tag_details"] == []
    assert not Tag.objects.filter(tag_name="budget planning").exists()


def test_a_value_that_was_not_proposed_is_the_same_404(session_client, proposed):
    client = session_client.client
    for response in (confirm_proposal(client, proposed.id, "risk appetite"),
                     reject_proposal(client, proposed.id, "risk appetite"),
                     # D-128: matched by dimension and value, so the proposed value under another
                     # dimension is not proposed either.
                     confirm_proposal(client, proposed.id, "budget planning", PROJECT_DIMENSION),
                     reject_proposal(client, proposed.id, "budget planning", PROJECT_DIMENSION)):
        assert response.status_code == 404
        assert response.json() == NOT_FOUND_BODY
    assert not Tag.objects.filter(tag_name__in=["risk appetite", "budget planning"]).exists()
    assert DocumentAnalysis.objects.get(document=proposed).proposed_tags == [PROPOSAL]


@pytest.mark.parametrize(
    "confirmed, rejected",
    [
        ("", ""),
        ("   ", "   "),
        # Each route's own bound (D-133): confirming creates a Tag, so the column's; a rejection
        # writes only JSON, so MAXIMUM_PROPOSED_TAG_LENGTH.
        ("x" * (NAME_MAX_LENGTH + 1), "x" * (MAXIMUM_PROPOSED_TAG_LENGTH + 1)),
    ],
    ids=["empty", "blank", "long"],
)
def test_a_blank_or_over_long_value_is_400_keyed_on_value(session_client, proposed, confirmed, rejected):
    for response in (confirm_proposal(session_client.client, proposed.id, confirmed),
                     reject_proposal(session_client.client, proposed.id, rejected)):
        assert response.status_code == 400, response.content
        assert set(response.json()) == {"value"}
    assert DocumentAnalysis.objects.get(document=proposed).proposed_tags == [PROPOSAL]


# --- The detail's two new fields ---------------------------------------------------------------


def test_the_detail_carries_null_classification_and_empty_tag_details_before_any_classification(
    session_client,
):
    document = make_document(session_client.user)
    body = detail(session_client.client, document.id).json()
    assert body["classification"] is None
    assert body["tag_details"] == []


def test_the_detail_carries_the_classification_and_every_link_sorted_by_dimension_then_name(
    session_client, stub_ai_service
):
    document = make_document(session_client.user)
    for dimension, name in ((PROJECT_DIMENSION, "bridge maintenance"), (PROCESS_DIMENSION, "procurement"),
                            (TOPIC_DIMENSION, "safety"), (PROJECT_DIMENSION, "harbour upgrade")):
        Tag.objects.create(tag_name=name, dimension=dimension)
    stub_ai_service.classification = classification(
        department="People",
        tags=[
            (TOPIC_DIMENSION, "safety", BELOW_THRESHOLD),
            (PROJECT_DIMENSION, "harbour upgrade", ABOVE_THRESHOLD),
            (PROCESS_DIMENSION, "procurement", ABOVE_THRESHOLD),
            (PROJECT_DIMENSION, "bridge maintenance", ABOVE_THRESHOLD),
        ],
    )
    classify(session_client.client, document.id)

    body = detail(session_client.client, document.id).json()

    assert set(body["classification"]) == CLASSIFICATION_KEYS
    assert body["classification"]["doc_type"] == POLICY
    assert [(entry["dimension"], entry["name"], entry["provisional"]) for entry in body["tag_details"]] == [
        (PROCESS_DIMENSION, "procurement", False),
        (PROJECT_DIMENSION, "bridge maintenance", False),
        (PROJECT_DIMENSION, "harbour upgrade", False),
        (TOPIC_DIMENSION, "safety", True),
    ]
    # ``tags`` keeps its shape and lists the applied links only.
    assert body["tags"] == {"project": ["bridge maintenance", "harbour upgrade"],
                            "process": ["procurement"], "topic": []}


def test_a_discarded_department_is_reported_as_such(session_client, stub_ai_service):
    document = make_document(session_client.user)
    stub_ai_service.classification = classification(department="Marketing")
    result = classify(session_client.client, document.id).json()["classification"]
    assert (result["machine_department"], result["department_outcome"]) == ("Marketing", ASSIGNMENT_DISCARDED)
    assert detail(session_client.client, document.id).json()["department"] == "People"


# --- The classification object's summary (D-139) -----------------------------------------------
#
# FR-10: "Each document displays a short summary and a list of key points". The analysis rows are
# written straight through the ORM here: these tests are about what the object shows of a stored
# summary, whatever wrote it.

SUMMARY = "How annual leave is requested, approved and carried over."
KEY_POINTS = ["Leave is requested in writing.", "A manager approves it."]
SUMMARY_MODEL = "summarising-model"


def analysed(document, **fields):
    return DocumentAnalysis.objects.create(document=document, classified_at=timezone.now(), **fields)


def test_the_detail_carries_the_stored_summary_its_key_points_and_whether_it_is_partial(session_client):
    document = make_document(session_client.user)
    analysed(document, summary=SUMMARY, key_points=KEY_POINTS, summary_truncated=True,
             summary_model=SUMMARY_MODEL, summarised_at=timezone.now())

    response = detail(session_client.client, document.id)

    assert response.status_code == 200, response.content
    result = response.json()["classification"]
    assert set(result) == CLASSIFICATION_KEYS
    assert result["summary"] == SUMMARY
    assert result["key_points"] == KEY_POINTS  # a list of strings, in the stored order
    # The summary's own flag, not the classifier's: the two differ on this row.
    assert (result["summary_truncated"], result["input_truncated"]) == (True, False)
    # Which model wrote the summary and when is a record, and no part of the body (D-139).
    raw = response.content.decode()
    for withheld in ("summary_model", "summarised_at", SUMMARY_MODEL):
        assert withheld not in raw


def test_the_detail_carries_an_empty_summary_for_an_analysis_without_one(session_client):
    """``""``, ``[]`` and ``false``, with the keys present: a document classified before
    ``documents 0016``, or one whose run wrote no summary."""
    document = make_document(session_client.user)
    analysed(document, input_truncated=True)  # the classifier's flag is not the summary's

    response = detail(session_client.client, document.id)

    assert response.status_code == 200, response.content
    result = response.json()["classification"]
    assert set(result) == CLASSIFICATION_KEYS
    assert (result["summary"], result["key_points"]) == ("", [])
    assert (result["summary_truncated"], result["input_truncated"]) == (False, True)
    raw = response.content.decode()
    assert "summary_model" not in raw and "summarised_at" not in raw


def test_an_employee_naming_an_administrator_only_document_gets_404_and_none_of_its_summary(
    employee_client, administrator_client, administrator
):
    """The summary is on the classification object, and that object travels only on a document the
    caller's scope resolved (D-46): out of scope is the same 404, with no word of the summary."""
    restricted = make_document(administrator, title="Board pack", roles=[ADMINISTRATOR_ROLE_NAME])
    analysed(restricted, summary="The directors' bonus pool is four per cent of profit.",
             key_points=["The pool is capped at two million."])

    refused = detail(employee_client, restricted.id)

    assert refused.status_code == 404
    assert refused.json() == NOT_FOUND_BODY
    for trace in (b"bonus pool", b"two million", b"summary", b"key_points"):
        assert trace not in refused.content

    # The mirror: the Administrator, whom the document admits, reads it.
    admitted = detail(administrator_client, restricted.id).json()["classification"]
    assert admitted["summary"] == "The directors' bonus pool is four per cent of profit."
    assert admitted["key_points"] == ["The pool is capped at two million."]


@pytest.mark.parametrize("url", [DOCUMENTS_URL, f"{DOCUMENTS_URL}/browse", "/api/dashboard"])
def test_no_list_of_documents_carries_the_summary(session_client, url):
    """The repository list, browse and the dashboard's recent documents return the document
    object, which has no ``classification``, so a stored summary rides on none of them. Only the
    detail, FR-10's own replies and a search result's three keys show it (D-139)."""
    document = make_document(session_client.user)
    analysed(document, summary=SUMMARY, key_points=KEY_POINTS, summary_truncated=True)

    response = session_client.client.get(url)

    assert response.status_code == 200, response.content
    raw = response.content.decode()
    assert str(document.id) in raw  # the document is in the list
    for trace in (SUMMARY, *KEY_POINTS, "key_points", "summary_truncated", "classification"):
        assert trace not in raw


# --- The 201 bodies of the upload and the reprocess ---------------------------------------------


def test_the_upload_201_carries_the_classification(session_client, upload):
    response = session_client.client.post(
        DOCUMENTS_URL, {"file": upload("sample.txt"), "title": "Sample"}, format="multipart"
    )
    assert response.status_code == 201, response.content
    result = response.json()["classification"]
    assert set(result) == CLASSIFICATION_KEYS
    assert result["machine_doc_type"] == DOCUMENT_TYPES[0]
    assert DocumentAnalysis.objects.filter(document_id=response.json()["doc_id"]).exists()


def test_the_upload_201_carries_null_when_the_classification_failed(session_client, upload, stub_ai_service):
    stub_ai_service.classification = outage
    response = session_client.client.post(
        DOCUMENTS_URL, {"file": upload("sample.txt"), "title": "Sample"}, format="multipart"
    )
    assert response.status_code == 201, response.content
    assert response.json()["classification"] is None
    assert response.json()["status"] == DOCUMENT_INDEXED


def test_a_422_upload_carries_no_classification_and_the_reprocess_201_does(
    session_client, upload, monkeypatch
):
    install(monkeypatch, ScriptedEmbedService(failures=MAXIMUM_EMBED_ATTEMPTS))
    failed = session_client.client.post(
        DOCUMENTS_URL, {"file": upload("sample.txt"), "title": "Sample"}, format="multipart"
    )
    assert failed.status_code == 422, failed.content
    assert "classification" not in failed.json()

    install(monkeypatch, ScriptedEmbedService())
    reprocessed = session_client.client.post(
        f"{DOCUMENTS_URL}/{failed.json()['doc_id']}/reprocess", {}, format="json"
    )
    assert reprocessed.status_code == 201, reprocessed.content
    assert set(reprocessed.json()["classification"]) == CLASSIFICATION_KEYS
    assert reprocessed.json()["status"] == DOCUMENT_INDEXED
