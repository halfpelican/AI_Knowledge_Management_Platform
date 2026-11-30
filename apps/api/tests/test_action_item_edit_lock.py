"""The action-item PATCH holds its meeting's lock and its item's from the item's read to the save
(D-145), so a deletion that arrives in between waits for the edit instead of racing it.

Until D-145 the PATCH took no lock. A meeting deleted between the item's read and the save made the
save find no row, insert one, and fail on the insert's foreign key to the meeting: an unhandled
500. An item deleted there, by another person's delete or by a Regenerate replacing an extracted
item nobody had touched, made the save re-create the item with the edit applied, marked edited, so
that later Regenerates kept it. One connection cannot show either window, because a deletion on
the edit's own connection never waits for the edit's locks. So each test here runs the real PATCH
on one connection and a real deletion on another.

The order is forced, never timed, as in apps/documents/tests/test_classification_lock_order.py: the
edit is paused just before its save, once it has read the item; the deletion starts, and the edit
goes on only once PostgreSQL shows the deletion waiting for a lock (``pg_locks``, read from the
main thread's own connection), or after WAIT_SECONDS if it never waits. On the code before D-145 it
never waits: it commits at once, and the test fails on that.

Each test runs from an Employee and an Administrator session.
"""

import threading
import time
from datetime import date

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from rest_framework.test import APIClient

from apps.api import views
from apps.core.constants import ADMINISTRATOR_ROLE_NAME, ROLE_NAMES
from apps.meetings.deletion import delete_meeting
from apps.meetings.models import ActionItem, Meeting
from apps.meetings.tests.summary_builders import TITLE, transcript

# Real transactions on two connections, so ``transaction=True``, with ``serialized_rollback`` for
# the reason test_classification_lock_order.py gives: a transactional test empties every table when
# it ends, the seeded roles included, and must load them again at the start of the next.
pytestmark = pytest.mark.django_db(transaction=True, serialized_rollback=True)

GUARD = "SET LOCAL lock_timeout = '10s'"  # a regression fails the test instead of hanging the suite
WAIT_SECONDS = 10
PASSWORD = "Edit-lock-pass-1!"
EDIT = {"description": "Send the revised notice"}


def a_session(role_name):
    """A new user holding ``role_name``, and a client logged in as them."""
    users = get_user_model().objects
    if role_name == ADMINISTRATOR_ROLE_NAME:
        user = users.create_superuser("ada.lock@example.com", PASSWORD, name="Ada Lock")
    else:
        user = users.create_user("erin.lock@example.com", PASSWORD, name="Erin Lock")
    return user, logged_in(user)


def logged_in(user):
    client = APIClient()
    client.force_login(user)
    return client


def a_meeting_with_an_extracted_item():
    meeting = Meeting.objects.create(
        title=TITLE, meeting_date=date(2026, 11, 10), transcript_text=transcript(),
        visible_to_roles=list(ROLE_NAMES),
    )
    item = ActionItem.objects.create(meeting=meeting, description="Send the notice", origin="ai", passages=[1])
    return meeting, item


def item_url(meeting, item):
    return f"/api/meetings/{meeting.id}/action-items/{item.id}"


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


def edit_while_deleting(monkeypatch, client, url, delete):
    """PATCH ``url`` with EDIT, and run ``delete()`` on another connection once the edit has read
    the item and is about to save it. Returns ``(outcome by name, whether the deletion waited)``."""
    holding, go_on, ready = threading.Event(), threading.Event(), threading.Event()
    pids, outcome = {}, {}
    edit_item = views.edit_action_item

    def paused_edit(*args, **kwargs):
        holding.set()
        go_on.wait(WAIT_SECONDS)
        return edit_item(*args, **kwargs)

    monkeypatch.setattr("apps.api.views.edit_action_item", paused_edit)

    def run(name, body):
        try:
            if name == "delete":
                pids[name] = backend_pid()
                ready.set()
            outcome[name] = body()
        except Exception as exc:  # recorded, so the assertion names it
            outcome[name] = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
        finally:
            connection.close()

    editing = threading.Thread(target=run, args=("edit", lambda: client.patch(url, EDIT, format="json")))
    deleting = threading.Thread(target=run, args=("delete", delete))
    editing.start()
    seen_waiting = False
    if holding.wait(WAIT_SECONDS):
        deleting.start()
        seen_waiting = ready.wait(WAIT_SECONDS) and wait_until_waiting_for_a_lock(pids["delete"])
    go_on.set()  # whatever was seen, so that no thread is left waiting
    editing.join(3 * WAIT_SECONDS)
    if deleting.ident is not None:  # started
        deleting.join(3 * WAIT_SECONDS)
    return outcome, seen_waiting


@pytest.mark.parametrize("role_name", ROLE_NAMES, ids=[name.lower() for name in ROLE_NAMES])
def test_a_meeting_deleted_while_an_edit_holds_it_waits_and_the_item_is_not_recreated(monkeypatch, role_name):
    """``delete_meeting`` locks the meeting's row first, so it waits for the edit, which then
    commits its 200. The deletion goes on and takes the meeting and the edited item with it."""
    _, client = a_session(role_name)
    meeting, item = a_meeting_with_an_extracted_item()

    def delete():
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(GUARD)
            delete_meeting(Meeting.objects.get(pk=meeting.pk))
        return "committed"

    outcome, seen_waiting = edit_while_deleting(monkeypatch, client, item_url(meeting, item), delete)

    edit = outcome.get("edit")
    assert seen_waiting, outcome  # the deletion waited for the edit: the interleaving intended
    assert getattr(edit, "status_code", edit) == 200, outcome
    assert edit.json()["description"] == EDIT["description"] and edit.json()["edited"] is True
    assert outcome.get("delete") == "committed", outcome
    assert not Meeting.objects.filter(pk=meeting.pk).exists()
    assert not ActionItem.objects.exists()


@pytest.mark.parametrize("role_name", ROLE_NAMES, ids=[name.lower() for name in ROLE_NAMES])
def test_an_item_deleted_while_an_edit_holds_it_waits_and_stays_deleted(monkeypatch, role_name):
    """The item DELETE route takes no meeting lock, so it is the item's own row lock, taken by the
    PATCH's read, that makes it wait. The edit commits its 200, then the delete its 204, and the
    item is gone: the save updated the row and did not insert one."""
    user, client = a_session(role_name)
    meeting, item = a_meeting_with_an_extracted_item()
    deleter = logged_in(user)  # another tab of the same person, or a colleague: either takes no lock

    outcome, seen_waiting = edit_while_deleting(
        monkeypatch, client, item_url(meeting, item), lambda: deleter.delete(item_url(meeting, item))
    )

    edit, deletion = outcome.get("edit"), outcome.get("delete")
    assert seen_waiting, outcome
    assert getattr(edit, "status_code", edit) == 200, outcome
    assert getattr(deletion, "status_code", deletion) == 204, outcome
    assert not ActionItem.objects.filter(pk=item.pk).exists()
    assert Meeting.objects.filter(pk=meeting.pk).exists()
