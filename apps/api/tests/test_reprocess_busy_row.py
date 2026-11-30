"""Reprocess keeps D-85's order without a thread waiting on a busy row (D-145).

The reprocess route decides its 404, 409 and 422 under the document's row lock (D-145). It asks for
that lock without waiting first: when the row is free, those answers come before the in-flight
slot, as D-85 has them. When another request holds the row (a reprocess running, a deletion, a
classification being confirmed), the route takes the caller's slot first and only then waits for
the row. Without that, every further reprocess of one document by one user waited on the row, each
holding a server thread, where D-85's slot had answered the second one 429 at once (the security
review of ``c812d5b``, finding 1).

One connection cannot hold a row against itself, so each test holds the document's row on a second
connection, as apps/documents/tests/test_classification_lock_order.py does, and runs the real route
on another. Each runs from an Employee and an Administrator session.
"""

import threading
import time

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection, transaction
from rest_framework.test import APIClient

from apps.api.ingestion_slot import ingestion_slot_key, release_ingestion_slot, take_ingestion_slot
from apps.core.constants import ADMINISTRATOR_ROLE_NAME, DOCUMENT_INDEXING_FAILED, ROLE_NAMES
from apps.documents.deletion import delete_document
from apps.documents.models import Document

# Real transactions on two connections, with ``serialized_rollback`` for the reason
# test_classification_lock_order.py gives.
pytestmark = pytest.mark.django_db(transaction=True, serialized_rollback=True)

GUARD = "SET LOCAL lock_timeout = '10s'"  # a regression fails the test instead of hanging the suite
WAIT_SECONDS = 10
ANSWERED_AT_ONCE_SECONDS = 5  # far above a 429's time, far below WAIT_SECONDS
PASSWORD = "Busy-row-pass-1!"
NOT_FOUND = {"detail": "No Document matches the given query."}


def a_session(role_name):
    """A new user holding ``role_name``, and a client logged in as them."""
    users = get_user_model().objects
    if role_name == ADMINISTRATOR_ROLE_NAME:
        user = users.create_superuser("ada.busy@example.com", PASSWORD, name="Ada Busy")
    else:
        user = users.create_user("erin.busy@example.com", PASSWORD, name="Erin Busy")
    client = APIClient()
    client.force_login(user)
    return user, client


def a_failed_document(uploader):
    return Document.objects.create(
        title="Harbour lease schedule", file_type="txt", uploaded_by=uploader,
        visible_to_roles=list(ROLE_NAMES), status=DOCUMENT_INDEXING_FAILED,
    )


def reprocess_url(document):
    return f"/api/documents/{document.pk}/reprocess"


def backend_pid():
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        return cursor.fetchone()[0]


def wait_until_waiting_for_a_lock(pid):
    """True once the backend ``pid`` is waiting for a lock, False after WAIT_SECONDS."""
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted)", [pid])
            if cursor.fetchone()[0]:
                return True
        threading.Event().wait(0.01)  # the next look, not an ordering
    return False


class RowHolder(threading.Thread):
    """Hold the document's row lock on its own connection until ``go_on``, then run ``then()``."""

    def __init__(self, document, then=lambda: None):
        super().__init__()
        self.document, self.then = document, then
        self.holding, self.go_on = threading.Event(), threading.Event()
        self.outcome = None

    def run(self):
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(GUARD)
                Document.objects.select_for_update().get(pk=self.document.pk)
                self.holding.set()
                self.go_on.wait(WAIT_SECONDS)
                self.then()
            self.outcome = "committed"
        except Exception as exc:  # recorded, so the assertion names it
            self.outcome = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
        finally:
            connection.close()


class Request(threading.Thread):
    """Send one reprocess on its own connection, recording that connection's backend pid."""

    def __init__(self, client, url):
        super().__init__()
        self.client, self.url = client, url
        self.started, self.pid, self.response = threading.Event(), None, None

    def run(self):
        try:
            self.pid = backend_pid()
            self.started.set()
            self.response = self.client.post(self.url, {}, format="json")
        except Exception as exc:  # recorded, so the assertion names it
            self.response = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
        finally:
            connection.close()


@pytest.mark.parametrize("role_name", ROLE_NAMES, ids=[name.lower() for name in ROLE_NAMES])
def test_a_second_reprocess_of_a_busy_document_is_the_429_at_once(role_name):
    """The caller's slot is held, as by their first reprocess, and that document's row is held, as
    that reprocess holds it while it runs. The second request is the in-flight 429 while the row is
    still held: no thread waits. Until this fix it waited for the row, holding its thread."""
    user, client = a_session(role_name)
    document = a_failed_document(user)
    holder = RowHolder(document)
    first = take_ingestion_slot(user)  # the first reprocess, still running
    try:
        holder.start()
        assert holder.holding.wait(WAIT_SECONDS)
        second = Request(client, reprocess_url(document))
        second.start()
        second.join(ANSWERED_AT_ONCE_SECONDS)
        answered_at_once = not second.is_alive()
    finally:
        holder.go_on.set()  # whatever was seen, so that no thread is left waiting
        holder.join(3 * WAIT_SECONDS)
        if second.ident is not None:
            second.join(3 * WAIT_SECONDS)
        release_ingestion_slot(user, first)

    assert answered_at_once, "the second reprocess waited for the row instead of answering 429"
    assert getattr(second.response, "status_code", second.response) == 429
    assert second.response.json()["code"] == "ingestion_in_flight"
    assert holder.outcome == "committed"


@pytest.mark.parametrize("role_name", ROLE_NAMES, ids=[name.lower() for name in ROLE_NAMES])
def test_a_reprocess_of_a_busy_document_takes_the_slot_then_waits_and_answers_what_it_finds(role_name):
    """The caller's slot is free and another request holds the row, then deletes the document. The
    reprocess takes the slot, waits for the row, and once the deletion commits answers the scoped
    lookup's 404, word for word. The slot is free again afterwards."""
    user, client = a_session(role_name)
    document = a_failed_document(user)
    holder = RowHolder(document, then=lambda: delete_document(Document.objects.get(pk=document.pk)))
    request = Request(client, reprocess_url(document))
    slot_held_while_waiting = False
    try:
        holder.start()
        assert holder.holding.wait(WAIT_SECONDS)
        request.start()
        assert request.started.wait(WAIT_SECONDS)
        seen_waiting = wait_until_waiting_for_a_lock(request.pid)
        slot_held_while_waiting = cache.get(ingestion_slot_key(user)) is not None
    finally:
        holder.go_on.set()
        holder.join(3 * WAIT_SECONDS)
        request.join(3 * WAIT_SECONDS)

    assert seen_waiting, "the reprocess did not wait for the row"
    assert slot_held_while_waiting, "the slot was not taken before the wait"
    assert holder.outcome == "committed"
    assert getattr(request.response, "status_code", request.response) == 404
    assert request.response.json() == NOT_FOUND
    assert not Document.objects.filter(pk=document.pk).exists()
    assert cache.get(ingestion_slot_key(user)) is None
