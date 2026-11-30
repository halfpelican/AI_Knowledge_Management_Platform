"""The invariant-2 cascade: a source's visibility change re-stamps its chunks.

CLAUDE.md section 6 invariant 2, in full, is what this module exists to make true:

    ``visible_to_roles`` is denormalised onto ``ContentChunks``, stamped at ingestion from
    the owning Document or Meeting, so invariant 1 is a predicate on the same table as the
    vector rather than a discipline someone has to remember. No query shape can rank
    first. Changing a source's visibility **re-stamps every one of its chunks in the same
    transaction** — that cascade is a model-level guarantee, not a convention, and it has
    its own test. See D-17.

**Why this has to exist at all, and what its absence cost.** The denormalised stamp is what
makes FR-11 structural (``apps/retrieval/scoping.py`` filters on the chunk row, so no query
shape can rank before it filters), and the price of denormalisation is that the derived copy
does not move when the original does. Until this module, nothing moved it: narrowing a
Document to ``[Administrator]`` and saving removed it from ``GET /api/documents``, whose
filter is on the source row, and left ``POST /api/ask`` answering an Employee with a
citation from it, because that filter is on the chunk, which still carried both roles. One
change, two filters, two different answers — the worse of them being the one that returns
content. That was measured, not argued, at Stage 4 item 11 and recorded there as a strict
xfail; this module is what takes the marker off.

**The general shape of the bug, because this is one instance of it.** A derived record does
not carry visibility of its own and nothing re-derives it: a chunk is stamped from its
source at ingestion, and an answer is generated under the role its asker held at the time.
When the source's visibility or the reader's role changes afterwards, something has to
revisit the derived record. Here it is revisited eagerly, at the moment of the change,
because the chunk stamp is a *stored predicate* that retrieval trusts without re-deriving.
Where the derived record is a stored *answer*, the same problem is answered the other way
round — re-filtered on read, through the same ``scoped_chunks`` predicate, because a
statement's citation is checked against the reader's role at the time of reading
(``apps/api/serializers.py``, the conversation turn). Two mechanisms, one rule: nothing
downstream of a stamp may be older than the stamp.

**No vector is touched and no text is re-read.** The embedding is a function of the chunk
text, which a visibility change does not alter, so re-embedding would be pure cost and a
re-index event where none happened (risk R10's rule is about the *model* changing, not the
scope). Only the stamp moves. Widening moves it exactly as narrowing does: a document
narrowed by mistake and widened again is answerable again, with no re-ingestion.

**No database foreign key can do this.** ``ContentChunks`` references its source as
``(source_type, source_id)`` with no FK (D-07), so there is no cascade for Postgres to
perform and no ``ON UPDATE`` to declare. It is application code by construction, which is
also why it belongs on the model rather than in a view: the write and the cascade have to be
the same event.

**A ``save()`` override, not a signal.** Both would run on a save, and the choice was made
on the two properties invariant 2 names — *same transaction* and *model-level guarantee*:

- ``post_save`` runs inside whatever transaction the caller happened to open. A save in
  autocommit — which is every ``document.save()`` not already inside an ``atomic()`` block —
  commits the source row *before* the receiver runs, so "in the same transaction as the
  source's own save" is literally false and a failure in the cascade leaves the source
  narrowed and its chunks wide. The override opens the ``atomic()`` block itself, so the two
  writes commit together or neither does, whatever the caller did.
- ``pre_save`` cannot know the save succeeded, so it would re-stamp chunks for a write that
  may still fail.
- A signal receiver is only connected if its module is imported, which is an ``AppConfig``
  import away from being silently absent. A guarantee that can be disconnected by an import
  is a convention. The override is on the class that owns the column.

**``QuerySet.update()`` is covered too**, by ``VisibilityCascadeQuerySet``, because
``update()`` bypasses ``save()`` and every signal by design and is reachable: it is how
``apps/api`` already writes several single-column changes, and an FR-15 bulk visibility edit
is the obvious next caller. Two paths write the column, so both cascade; an upsert through
``bulk_create()`` is a third, covered since D-144 (below).

**COVERAGE, MEASURED RATHER THAN REASONED — and corrected on 25 September 2026.** This
paragraph previously said ``bulk_update()`` and ``bulk_create()`` were not covered. That was
**wrong**, and wrong in the *safe* direction, which is worse for maintenance than being wrong
the other way round: a reader who believes ``bulk_update`` is uncovered does not write the
test for it, so the claim protects nothing and suppresses the check that would have. Measured
on **Django 5.2.17**, against the real database, every ORM write path that reaches the column,
and, since D-144's review on 30 November 2026, every route found that goes around it:

===========================================================  ==========
write path                                                   cascades
===========================================================  ==========
``save()``                                                   yes
``save(update_fields=["visible_to_roles"])``                 yes
``save(update_fields=[...])`` not naming the column          no write, so nothing to cascade
``QuerySet.update()``                                        yes
``QuerySet.update()`` filtered on the column being written   yes
expression update (``F()``, ``Func``, ``Value``)             yes — and it stamps the value the database stored
``bulk_update()``                                            **yes, but see below**
``update_or_create()``                                       yes
``bulk_create(update_conflicts=True, update_fields=[...])``  **yes, since 30 November 2026 — see below**
``_base_manager``: ``update()``, upsert, ``bulk_update()``   no — see the last paragraph
any other queryset, e.g. ``QuerySet(model=Document)``        no — see the last paragraph
deserialization's raw save (``loaddata``)                    no — see the last paragraph
a direct ``save_base()`` call                                no — see the last paragraph
a ``RunPython`` data migration's historical model            no — see the last paragraph
a direct write to ``ContentChunk.visible_to_roles``          no — see the last paragraph
raw SQL, ``psql``                                            no
===========================================================  ==========

``update_or_create`` cascades because it ends in ``save()``.

Django 5.2 still accepts ``save()``'s arguments positionally, with a deprecation warning. The
mixin reads them as the keywords they stand for, so each ``save`` row above holds for both
spellings. That is new in D-144: until then the guard read ``update_fields`` from the keywords
alone, so ``save(False, False, None, ["status"])`` on a stale instance pushed its wider
in-memory scope onto the chunks while Django wrote only ``status``. The hole dated from
D-47's override, and D-144's second round found and measured it.

**``bulk_update()`` cascades BY ACCIDENT, not by design, and that is worth knowing rather
than relying on.** Django implements it internally as ``self.filter(pk__in=pks).update(
**kwargs)`` — so it inherits ``VisibilityCascadeQuerySet.update`` for free. The coverage is
therefore held hostage to a dependency's implementation detail: a Django release that
reimplements ``bulk_update`` as a single ``CASE WHEN`` statement would make invariant 2 false
again **with every existing test still green**, which is the same shape as the original
defect — true where it was checked and false where it was used. The test that guards it is
consequently BEHAVIOURAL (``apps/core/tests/test_visibility_cascade.py``, the write-path
matrix): it asserts the condition invariant 2 states — every chunk carries its source's
scope — over each write path in turn, so it fails on a Django upgrade rather than on a
refactor of this module.

**``bulk_create(update_conflicts=True, update_fields=["visible_to_roles"])`` cascades too —
closed on 30 November 2026 (D-144).** From 25 September 2026 until then it was a KNOWN HOLE,
pinned by a test rather than fixed, because an unpinned "not covered" claim is exactly how
invariant 2's own falsehood survived thirteen days. It is an INSERT ... ON CONFLICT DO UPDATE,
which never touches ``save()`` and is not routed through ``update()``, so an upsert writing the
column left the chunks carrying the old scope. Nothing in this repository upserted a source,
and the hole was closed before anything did, by ``VisibilityCascadeQuerySet.bulk_create``. An
upsert reaches it through ``objects``, through a related manager and through ``abulk_create``,
but not through ``_base_manager`` or a queryset built by hand (below). The pinning test,
``test_bulk_create_upsert_is_a_known_hole_and_does_not_cascade``, failed against the fix as it
was written to, and was replaced: the write-path matrix now carries the upsert for both
sources. One point is easy to get wrong, and was measured rather than assumed: the rows to
re-stamp are found by their ``unique_fields`` values, not by ``obj.pk``. Every source here has
a pk before the INSERT (a Python-side ``uuid4``), so an upsert that conflicts on another
unique column — ``Document.content_hash`` — updates a stored row with a different pk, and
Django leaves ``obj.pk`` naming a row that does not exist. That case has its own test. The
fix's review the same day found three more ways to get it wrong, all closed:

- ``unique_fields`` or ``update_fields`` given as an iterator. Django and the override both
  read it, so the second reader found it empty: the re-stamp was skipped, or Django refused
  the call. Both are now read once into lists.
- An empty batch without ``unique_fields``, which raised where Django returns ``[]``.
- A ``unique_fields`` value the database stores differently from how it was sent, such as a
  varchar padded with spaces past its length. The read-back then cannot find that row.

That last case now fails closed. The read-back is governed by rules rather than by a list of
the cases found so far, and ``VisibilityCascadeQuerySet.bulk_create``'s docstring states
them. An upsert that breaks one is refused with ``UpsertCascadeError``, and nothing it wrote
to the database remains; a file a ``FileField`` stored during the INSERT is not removed. The
rules assume a key value prepares to the same database value every time, as Django's own field
values do. Each of D-144's later reviews found a case the wording before it
missed: keys Python compares differently from the database, a NULLS NOT DISTINCT constraint
on one column and then on several, and an expression given as a key.

**What is not covered, measured on 30 November 2026 for D-144's reviews.** Seven routes write a
source's ``visible_to_roles``, or a chunk's, without the cascade. The table names each:

- ``_base_manager``. Django builds a model's base manager as a plain ``Manager`` unless
  ``Meta.base_manager_name`` names another, so ``Document._base_manager`` and
  ``Meeting._base_manager`` run a plain ``QuerySet``. Their ``update()``, upsert and
  ``bulk_update()`` reach none of the overrides here.
- Any other queryset that is not a ``VisibilityCascadeQuerySet``, such as one built by hand
  with ``models.QuerySet(model=Document)``. Its ``update()`` and upsert are Django's own, and
  ``Meta.base_manager_name = "objects"`` would close the route above but not this one.
- Deserialization, which is how ``loaddata`` writes. ``DeserializedObject.save()`` calls
  ``Model.save_base(raw=True)`` directly, so the mixin's ``save()`` never runs.
- A direct ``save_base()`` call, which skips the mixin's ``save()`` in the same way.
- A historical model in a ``RunPython`` data migration. It is built from migration state,
  which records neither the mixin nor this manager.
- A direct ORM write to ``ContentChunk.visible_to_roles``. That changes the chunk side, which
  carries no cascade by design. ``apps/api/tests/test_source_rows_fail_closed.py`` builds its
  disagreement this way.
- Raw SQL and a ``psql`` session, which are outside the ORM entirely.

Closing any of the first five is a decision for the project lead, not taken here. ``manage.py
reindex`` re-derives the stamp from the source as it rebuilds each chunk, so it is correct by
a different route. The remedy for a known disagreement is ``restamp_chunks`` below, called
directly.
"""

import warnings
from collections import defaultdict

from django.apps import apps as installed_apps
from django.db import models, transaction
from django.utils.deprecation import RemovedInDjango60Warning

VISIBILITY_FIELD = "visible_to_roles"

# ``Model.save()``'s parameters in the order Django 5.2 still accepts them positionally, with
# the defaults its duplicate check compares against: ``Model._parse_save_params`` (D-144).
_SAVE_PARAMETERS = {
    "force_insert": False,
    "force_update": False,
    "using": None,
    "update_fields": None,
}


def _chunk_model():
    """``ContentChunk``, resolved at call time.

    Looked up through the app registry rather than imported at module scope so that
    ``apps.documents.models`` and ``apps.meetings.models`` can both import this module:
    ``ContentChunk`` lives in the first of those, and a module-level import here would be a
    cycle the moment ``Document`` used the mixin.
    """
    return installed_apps.get_model("documents", "ContentChunk")


def restamp_chunks(*, source_type: str, source_ids, visible_to_roles) -> int:
    """Re-stamp every chunk of these sources with this scope. Returns rows written.

    One UPDATE statement, and the ``exclude`` is what makes it cheap enough to run on every
    save that writes the column: a chunk already carrying the scope is not rewritten, so the
    ordinary case (a save that did not change the visibility, or a source with no chunks
    yet) writes nothing and needs no record of what the previous value was. That is the
    whole reason there is no change detection in this module — nothing has to remember the
    old array, compare it, or keep a shadow copy on the instance that a ``refresh_from_db``
    could invalidate. The cascade is stated as a condition to restore rather than as a diff
    to apply: **every chunk of this source carries this source's scope**, which is true
    afterwards whether or not it was true before.

    Array equality in Postgres is ordered, so ``["Employee", "Administrator"]`` and
    ``["Administrator", "Employee"]`` are different values and the second would be rewritten
    over the first. That is correct rather than merely harmless: the chunk is meant to carry
    the source's array, and ``scoped_chunks`` tests membership, so neither order changes who
    may read it.
    """
    roles = list(visible_to_roles)
    identifiers = list(source_ids)
    if not identifiers:
        return 0
    return (
        _chunk_model()
        .objects.filter(source_type=source_type, source_id__in=identifiers)
        .exclude(**{VISIBILITY_FIELD: roles})
        .update(**{VISIBILITY_FIELD: roles})
    )


def _restamp_stored_scopes(source_type: str, stored) -> None:
    """Re-stamp each source's chunks with the scope its row stores: one UPDATE per scope.

    ``stored`` is ``(pk, visible_to_roles)`` pairs read back from the source table after the
    write, so the chunks get what the database holds rather than what the caller passed.
    Shared by ``update()`` and ``bulk_create()``. ``restamp_chunks`` is looked up when this
    runs, not bound here, so a test that replaces it reaches both callers.
    """
    by_scope = defaultdict(list)
    for identifier, roles in stored:
        by_scope[tuple(roles)].append(identifier)
    for roles, identifiers in by_scope.items():
        restamp_chunks(source_type=source_type, source_ids=identifiers, visible_to_roles=list(roles))


class UpsertCascadeError(RuntimeError):
    """An upsert whose rows the cascade could not follow, refused with nothing left in the database.

    ``VisibilityCascadeQuerySet.bulk_create`` raises this before the INSERT, for a key the
    database would compute, and inside its ``atomic()``, when the read-back finds fewer rows
    than were written, which undoes the INSERT. Either way no source is left narrowed with
    wide chunks when a caller sees it. It subclasses ``RuntimeError``, not a database error,
    on purpose. This project turns ``IntegrityError`` into a 409 duplicate or a name clash
    (``apps/api/views.py``, ``apps/documents/taxonomy.py``), and a startup check treats
    ``DatabaseError`` as the database being unavailable. A refused cascade is none of those.
    The one production handler that names ``RuntimeError`` (``apps/ingestion/audio.py``) wraps
    WAV header decoding, which never runs an upsert, so this reaches the caller as what it is.
    A handler that catches every ``Exception`` would catch it whatever its base.
    """


class VisibilityCascadeQuerySet(models.QuerySet):
    """A queryset whose ``update()`` cascades a visibility change to the chunks, and whose
    ``bulk_create()`` does too when it upserts the column (below, D-144).

    ``update()`` is a single SQL statement that never instantiates a model, so it runs no
    ``save()`` and sends no signal — the documented behaviour, and the reason a guarantee
    placed only on ``save()`` is one ``objects.filter(...).update(...)`` away from being
    bypassed.

    The affected primary keys are read **before** the update, because the queryset's own
    filter may be on the column being written (``filter(visible_to_roles=[...]).update(
    visible_to_roles=[...])`` matches nothing once it has run) and because a filter on
    anything else may equally stop matching. The new scope is then read back from the rows
    rather than taken from ``kwargs``, so an expression — ``F()``, ``Value()``, a
    ``Func`` appending a role — cascades the value the database actually stored instead of
    an object this method would have to interpret. Grouping by the stored array means one
    statement per distinct scope, which is one statement in every real case.

    Two rules govern the concurrency, both from D-144:

    - **The UPDATE touches only the rows just read that still match the queryset's own
      filter.** The read and the UPDATE are two statements, and under READ COMMITTED another
      connection can commit a row into the filter between them. A row that enters the filter
      late is not updated, and the count returned does not include it. A row that leaves the
      filter in between is not updated either.
    - **The read-back is locked** (``SELECT ... FOR UPDATE``). A write to a row read here
      either committed before the read-back, which then sees it, or waits until this
      transaction commits, and its own cascade runs after this one. If that write also holds
      a row this transaction has locked, Postgres detects the deadlock and aborts one of the
      two transactions, which rolls back whole.

    Without the first rule, an UPDATE on the filter alone updated a row that was never read,
    so its chunks kept the old scope. That was measured with two connections in D-144's fourth
    round and dated from D-47's override. Without the second rule, a row that had left the
    filter could be re-scoped between the read-back and the re-stamp, and the re-stamp then
    widened its chunks past its source. D-144's fifth round reproduced that and closed it.
    """

    def update(self, **kwargs):
        if VISIBILITY_FIELD not in kwargs:
            return super().update(**kwargs)
        source_type = self.model.visibility_source_type
        with transaction.atomic():
            identifiers = list(self.values_list("pk", flat=True))
            # D-144: only the rows read above, and only if they still match the filter.
            updated = models.QuerySet.update(self.filter(pk__in=identifiers), **kwargs)
            stored = (
                self.model._default_manager.filter(pk__in=identifiers)
                .select_for_update()
                .values_list("pk", VISIBILITY_FIELD)
            )
            _restamp_stored_scopes(source_type, stored)
            return updated

    def bulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=False,
        update_fields=None,
        unique_fields=None,
    ):
        """An upsert that writes ``visible_to_roles`` re-stamps the chunks of every row it wrote.

        ``bulk_create(update_conflicts=True, ...)`` is an ``INSERT ... ON CONFLICT DO UPDATE``:
        no ``save()``, no signal, and not routed through ``update()``. It reaches this method
        through ``objects``, through a related manager, which Django builds from the default
        manager, and through ``abulk_create``, which Django implements as
        ``sync_to_async(self.bulk_create)``. It does not reach it through ``_base_manager``,
        or through any queryset that is not this class (the module docstring's last
        paragraph). ``update_fields`` and ``unique_fields`` are read once into lists and
        forwarded as lists, because Django iterates both and so does this method, and an
        iterator would reach the second reader empty. In an upsert that writes the column,
        ``objs`` is read once into a list too, so that every object is checked before anything
        is written. Every other argument is forwarded as given, and Django's return value is
        returned. The cascade runs only when ``update_conflicts`` is set and ``update_fields``
        names the column, mirroring what the write wrote as ``save(update_fields=...)`` does:
        a plain insert creates rows, and ``ignore_conflicts`` writes nothing over a row that
        exists, so neither changes the scope of a row that already has chunks.

        **The rows are found by their key values, not by ``obj.pk``.** Both sources have a
        Python-side ``uuid4`` primary key, so every object has a pk before the INSERT. A
        conflict on another unique column, ``Document.content_hash``, updates the stored row,
        whose pk is different, and Django leaves ``obj.pk`` as it was: for these models the
        INSERT has no RETURNING clause at all. A cascade keyed on ``obj.pk`` would look for a
        row that does not exist and re-stamp nothing. **The read-back follows four rules, and
        an upsert that breaks one is refused with** ``UpsertCascadeError``, **leaving nothing
        it wrote to the database:**

        1. An object whose pk or any ``unique_fields`` value is an expression is refused before
           the INSERT. The database computes such a value, and evaluating it again for the
           read-back need not give the same row.
        2. Each object is matched by its key values as they are sent to the database, each
           field's ``get_prep_value``, and the rows written are counted by those values, once
           each. This assumes a value prepares to the same database value every time, as
           Django's own field values do.
        3. An object with a NULL in its key is matched on its whole key, with its NULL columns
           required to be NULL, and on its own pk.
        4. The read-back must find as many rows as were counted, or the upsert is rolled back
           inside the ``atomic()``.

        Examples, not an exhaustive list: 1 and True in a varchar column are two rows, and a
        UUID and its string are one. With ``batch_size``, two objects can name one row from
        separate statements, and it counts once. A varchar value padded past its length is
        stored without the padding, so the value as sent finds nothing and the upsert is
        refused. A non-empty batch always has ``unique_fields``: on Postgres Django refuses
        ``update_conflicts`` without it, before any SQL runs. An empty batch returns before
        anything is read, and issues no SQL, as Django's own does.

        The stored scope is then read back and grouped as ``update()`` does, inside the same
        ``atomic()`` as the INSERT, so a failed re-stamp takes the upsert with it. Each of
        these points was measured on Django 5.2.17 and Postgres 16 for D-144, not assumed.
        """
        if update_fields is not None:
            update_fields = list(update_fields)
        if unique_fields is not None:
            unique_fields = list(unique_fields)
        options = {
            "batch_size": batch_size,
            "ignore_conflicts": ignore_conflicts,
            "update_conflicts": update_conflicts,
            "update_fields": update_fields,
            "unique_fields": unique_fields,
        }
        if not update_conflicts or VISIBILITY_FIELD not in (update_fields or ()):
            return super().bulk_create(objs, **options)
        objs = list(objs)
        if not objs:
            return super().bulk_create(objs, **options)
        meta = self.model._meta
        fields = [
            meta.get_field(meta.pk.name if name == "pk" else name) for name in unique_fields or ()
        ]
        for obj in objs:
            # Rule 1 (D-144): no key the database computes. Checked before the INSERT.
            if any(
                hasattr(value, "resolve_expression")
                for value in (obj.pk, *(getattr(obj, field.attname) for field in fields))
            ):
                raise UpsertCascadeError(
                    "bulk_create(update_conflicts=True) was given an expression as a pk or key "
                    "value. The database computes it, so the rows written could not be found "
                    "again to re-stamp their chunks; nothing was written (invariant 2, D-144)."
                )
        with transaction.atomic():
            created = super().bulk_create(objs, **options)
            terms = {}  # one per row written, so a row named twice counts once
            for obj in created:
                values = {field.attname: getattr(obj, field.attname) for field in fields}
                nulls = [name for name, value in values.items() if value is None]
                if nulls:
                    # Rule 3: the whole key, NULL columns required NULL, and the pk. By value
                    # alone, content_hash=None would mean IS NULL, every hashless row.
                    known = {name: value for name, value in values.items() if value is not None}
                    terms[("pk", obj.pk)] = models.Q(
                        pk=obj.pk, **known, **{f"{name}__isnull": True for name in nulls}
                    )
                else:
                    # Rule 2: keyed by the value as sent to the database, not as Python
                    # compares it.
                    key = tuple(
                        (field.attname, field.get_prep_value(values[field.attname]))
                        for field in fields
                    )
                    terms[key] = models.Q(**values)
            written = models.Q(pk__in=[])  # matches nothing until a term is added
            for term in terms.values():
                written |= term
            stored = list(
                self.model._default_manager.filter(written).values_list("pk", VISIBILITY_FIELD)
            )
            if len(stored) < len(terms):
                raise UpsertCascadeError(
                    f"bulk_create(update_conflicts=True) wrote {len(terms)} row(s) and its "
                    f"unique_fields values find {len(stored)} of them, so their chunks could "
                    "not be re-stamped; the upsert was rolled back (invariant 2, D-144)."
                )
            _restamp_stored_scopes(self.model.visibility_source_type, stored)
            return created


class VisibilityCascadeMixin:
    """Mixin for a source model whose ``visible_to_roles`` chunks must follow.

    A plain mixin rather than an abstract model, and a manager rather than a field: neither
    adds a column, an option or a base Django's autodetector records, so the cascade needs
    **no migration** — which matters, because it is being added to two tables that already
    have applied migrations in other environments and migrations here are additive (CLAUDE.md
    section 7).

    A model using this declares ``visibility_source_type`` (one of ``SOURCE_TYPES``) and
    sets ``objects = VisibilityCascadeQuerySet.as_manager()``. Listed before ``models.Model``
    in the bases so that this ``save`` is the one that runs.
    """

    #: The ``ContentChunks.source_type`` value this model's rows are the source of.
    visibility_source_type: str = ""

    def save(self, *args, **kwargs):
        """Save, then re-stamp this source's chunks if the save wrote ``visible_to_roles``.

        Arguments given positionally are read as the keywords they stand for, in Django's own
        order, before anything looks at them, and only keywords are passed on. The hole this
        closed dated from D-47's override, and D-144's second round found and measured it.
        The guard below read ``update_fields`` from the keywords alone, so
        ``save(False, False, None, ["status"])`` on a stale instance pushed its wider
        in-memory scope onto the chunks while Django wrote only ``status``.
        """
        if args:
            # D-144: Django 5.2 still accepts save()'s arguments positionally, deprecated.
            # They are read here with Django's warning, order and errors, and passed on as
            # keywords, so the guard sees a positional update_fields. RemovedInDjango60Warning:
            # remove this block when Django removes positional arguments.
            warnings.warn(
                "Passing positional arguments to save() is deprecated",
                RemovedInDjango60Warning,
                stacklevel=2,
            )
            if len(args) > len(_SAVE_PARAMETERS):
                raise TypeError(
                    f"Model.save() takes from 1 to {len(_SAVE_PARAMETERS) + 1} positional "
                    f"arguments but {len(args) + 1} were given"
                )
            for name, value in zip(_SAVE_PARAMETERS, args):
                if kwargs.get(name, _SAVE_PARAMETERS[name]) is not _SAVE_PARAMETERS[name]:
                    raise TypeError(f"Model.save() got multiple values for argument '{name}'")
                kwargs[name] = value
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            # Read once and forwarded as a list: Django iterates it again, and an iterator
            # read here first would reach Django empty and fail its own assertion (D-144).
            update_fields = kwargs["update_fields"] = list(update_fields)
        if update_fields is not None and VISIBILITY_FIELD not in update_fields:
            # The save did not write the column, so the chunks are not stale with respect to
            # it, and the instance's in-memory array may itself be the stale thing —
            # ``save(update_fields=["status"])`` is how ingestion advances a document, and
            # cascading from that instance would push a possibly outdated scope onto rows
            # that were correct. The cascade mirrors what the save wrote, exactly.
            return super().save(**kwargs)
        with transaction.atomic():
            # Invariant 2's "in the same transaction": the block is opened here rather than
            # relied upon from the caller, so a failure in either write rolls back both and a
            # source is never narrowed while its chunks stay wide. Nested inside a caller's
            # ``atomic()`` this is a savepoint, which composes the same way.
            super().save(**kwargs)
            restamp_chunks(
                source_type=self.visibility_source_type,
                source_ids=[self.pk],
                visible_to_roles=getattr(self, VISIBILITY_FIELD),
            )
