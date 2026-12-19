"""Subqueries (v0.27.0): a QuerySet used as a filter value in another QuerySet, compiled to a sub-SELECT.

Internal, except :class:`Subquery` (re-exported as ``surreal_orm_lite.Subquery``).

``Post.objects().filter(author__in=Subquery(active))`` — or ``author__in=active``: a QuerySet given as a filter
value is read as ``Subquery(qs)`` — sends **one** statement, inside which the server runs the inner queryset::

    { LET $_sq0 = (SELECT VALUE id FROM person WHERE active = $_f0); (SELECT * FROM post WHERE author IN $_sq0) };

- **A block, not a prelude.** The official SDK's ``query()`` returns the first statement's result only, so the full
  SurrealDB-ORM's two statements ``LET $_sq0 = (…); SELECT …;`` read ``None``. A block is one statement, whose value
  is its last one, on 2.x, 3.x and the embedded engine, over WebSocket and HTTP, in a buffered batch and in an
  interactive transaction. Its ``LET`` s are scoped to the block (a bound ``$_sq0`` is shadowed), each evaluated
  once, innermost first; the trailing statement is parenthesised, without which 2.x answers ``None``.
- **Once, in a ``LET``.** SurrealDB 3.2.0 to 3.3.4 give an inline uncorrelated sub-SELECT with ``ORDER BY`` and
  ``LIMIT`` its value for the first outer row only (surrealdb/surrealdb#7470, fixed in 3.3.5). Bound once in a
  ``LET`` it is right on every release, and evaluated once instead of once per outer row.
- **``_sqv``.** A subquery ordered by a field compiles to ``(SELECT <column> AS _sqv, <order columns> FROM … ORDER
  BY …)._sqv``: 2.x refuses ``SELECT VALUE x … ORDER BY y`` and orders wrongly by a column it selects only under
  an alias, while this form is right on every line. ``_sqv`` (:data:`VALUE_ALIAS`) and ``_sq<N>``
  (:data:`LET_PREFIX`) are reserved names.
- **The first value.** ``exact``, ``gt``, ``gte``, ``lt``, ``lte``, ``contains`` and ``not_contains``
  (:data:`FIRST_VALUE_LOOKUPS`) compare with the subquery's first value, guarded:
  ``($_sq0 != [] AND x > array::first($_sq0))``. ``array::first([])`` is ``NONE``, and ``x > NONE`` would match
  every record. ``in``, ``not_in``, ``containsall`` and ``containsany`` (:data:`COLLECTION_LOOKUPS`) compare with
  all its values.
- **Live queries** keep the sub-SELECT inline (a ``LIVE SELECT`` cannot sit in a block), which is right there: the
  server evaluates it on every notification. SurrealDB 3.x accepts one whose subquery reads a table that does not
  exist and then never notifies, so the live query first reads each such table (``RETURN [(SELECT VALUE id FROM
  <t> LIMIT 1), …];``) and raises (:func:`live_table_missing`) when the server says one is missing.
- **A subquery table that does not exist** reads as empty on 2.x and on the embedded engine. SurrealDB 3.x raises
  "The table '<t>' does not exist"; :func:`missing_table` recognises only the server's own forms of that error
  (never the sentence inside another error, which may quote a value the statement read). The ORM then asks the
  server whether ``<t>`` exists (:data:`TABLE_PROBE`, the name bound) and, only when the server confirms it does
  not, sends the statement once more with every subquery of that table bound to an empty array
  (``LET $_sq0 = <array> [];``, :data:`EMPTY`), so a missing table reads as empty on every line, as the ORM reads any
  missing table. Any other error is the
  server's, relayed unchanged: a subquery is never read as empty because an error mentions its table.
  SurrealDB 4.1 refuses a ``<|K,EF|>`` search in a ``LET`` inside a block that writes (``UPDATE``/``DELETE``) whose
  table does not exist as a search without a vector index (:func:`knn_needs_an_index`), before it looks for the
  table (a read still says that the table does not exist): there the ORM asks the server about each subquery table
  in turn, and a confirmed missing one is bound to ``[]`` the same way.

:class:`SubqueryCompiler` is what one statement's subqueries share: the ``LET`` s, the tables they read, the
``variables()`` merged into the statement and the querysets being rendered.

**One connection (v0.29.0).** A subquery runs in the database of the statement around it, so its model must run on
the connection of the statement's model: :meth:`SubqueryCompiler.reference` raises otherwise
(``routing.check_subquery()``), and for a link the inner queryset follows to a model of another connection
(``routing.check_links()``), when the statement compiles — before any request, a live query included.

``query_set`` and ``utils`` import this module, never the other way round at import time: ``QuerySet`` is
imported lazily, for ``isinstance``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from . import routing as _routing
from ._sdk import NotFoundError, ServerError, ThrownError

if TYPE_CHECKING:
    from .query_set import QuerySet

#: The alias an ordered subquery selects its column under, read back with ``._sqv`` (reserved).
VALUE_ALIAS: Final = "_sqv"
#: The prefix of the block-scoped ``LET`` that binds each subquery: ``$_sq0``, ``$_sq1``… (reserved).
LET_PREFIX: Final = "_sq"
#: The value a subquery of a missing table is bound to: an empty array written as a cast, not the literal ``[]``, which
#: SurrealDB 4.x folds next to a KNN operator (``id IN [] AND <|k|>``) and then refuses the statement ("no KNN operator
#: found in WHERE condition"). Every line reads it as ``[]``.
EMPTY: Final = "<array> []"
#: A reference to a ``LET`` of the statement (``$_sq0``…), matched whole.
_LET_REFERENCE: Final = re.compile(rf"\${LET_PREFIX}\d+\b")
#: The lookups that compare a field with all the values of a subquery.
COLLECTION_LOOKUPS: Final = frozenset({"in", "not_in", "containsall", "containsany"})
#: The lookups that compare a field with the first value of a subquery (no record when it is empty).
FIRST_VALUE_LOOKUPS: Final = frozenset({"exact", "gt", "gte", "lt", "lte", "contains", "not_contains"})

#: SurrealDB 3.x's message for a table that does not exist, matched whole (``fullmatch``), never searched for.
_MISSING_TABLE: Final = re.compile(r"The table '([^']+)' does not exist")
#: The prefix SurrealDB 3.1 gives that message when a ``LET`` inside a block reads the table (a ``ThrownError``).
_THROWN_PREFIX: Final = "An error occurred: "
#: SurrealDB 4.1's refusal of a ``<|K,EF|>`` search on a field without an HNSW or DiskANN index, matched whole
#: (``fullmatch``): the server sends it for a ``LET`` inside a block whose table does not exist too.
_KNN_NEEDS_AN_INDEX: Final = re.compile(
    r"Invalid query: The KNN operator `<\|\d+,\d+\|>` needs an HNSW or DiskANN index on `[^`]+`; define one, or name a "
    r"distance to search without an index, as in `<\|\d+,EUCLIDEAN\|>`\."
)
#: Asks the server whether a table exists, the name bound as ``$table``: SurrealDB 3.x answers a ``NotFoundError``
#: naming it when it does not (``LIMIT 1``: 3.1 answers ``[]`` to ``LIMIT 0`` without looking), rows or ``[]``
#: when it does; 2.x and the embedded engine always answer rows or ``[]``.
TABLE_PROBE: Final = "SELECT VALUE id FROM type::table($table) LIMIT 1;"


class Subquery:
    """A QuerySet used as a filter value in another QuerySet, compiled to a sub-SELECT the server runs (v0.27.0).

    Same name and import as the full SurrealDB-ORM::

        from surreal_orm_lite import Subquery

        active = Person.objects().filter(active=True)
        posts = await Post.objects().filter(author__in=Subquery(active)).exec()
        posts = await Post.objects().filter(author__in=active).exec()           # the same: a QuerySet is a subquery
        oldest = Person.objects().order_by("-age").limit(1)
        theirs = await Post.objects().filter(author__in=Subquery(oldest)).count()
        best = Post.objects().select("score").order_by("-score").limit(1)
        top = await Post.objects().filter(score=Subquery(best)).exec()            # compared with its first value

    The inner queryset selects its record ids, or the one field given to ``select()``; ``filter()``, ``Q``,
    ``nearby()``, ``order_by()``, ``limit()``, ``offset()`` and ``variables()`` apply, and its ``fetch()`` is
    ignored (as in the full SurrealDB-ORM). It is read when the outer
    queryset runs (changing it afterwards changes the subquery), never on its own, and in the same statement: one
    request, one consistent read. ``in``, ``not_in``, ``containsall`` and ``containsany`` compare with all its
    values; ``exact``, ``gt``, ``gte``, ``lt``, ``lte``, ``contains`` and ``not_contains`` with its first value
    (order it to choose which), and match no record when it is empty.

    Args:
        queryset: the inner ``QuerySet`` (``Model.objects()…``).

    Raises:
        TypeError: ``queryset`` is not a ``QuerySet``.
    """

    __slots__ = ("queryset",)

    queryset: QuerySet

    def __init__(self, queryset: QuerySet) -> None:
        from .query_set import QuerySet

        if not isinstance(queryset, QuerySet):
            raise TypeError(not_a_queryset(queryset))
        self.queryset = queryset

    def __repr__(self) -> str:
        return f"Subquery({self.queryset!r})"

    def __eq__(self, other: object) -> bool:
        """Two subqueries are equal when they wrap the same queryset object."""
        if not isinstance(other, Subquery):
            return NotImplemented
        return self.queryset is other.queryset

    def __hash__(self) -> int:
        return id(self.queryset)


def subquery_of(value: object) -> Subquery | None:
    """The subquery a filter value stands for: the ``Subquery`` itself, ``Subquery(value)`` for a QuerySet, else ``None``."""
    if isinstance(value, Subquery):
        return value
    from .query_set import QuerySet

    if isinstance(value, QuerySet):
        return Subquery(value)
    return None


def missing_table(exc: BaseException) -> str | None:
    """The table SurrealDB 3.x's own missing-table error names, else ``None``.

    Only the server's exact forms, as SurrealDB 3.3 and 3.1 send them (over WebSocket and HTTP) for a table a
    statement reads before anyone wrote to it:

    - a ``NotFoundError`` whose whole message is ``The table '<t>' does not exist`` and whose details name the
      same table (``{"kind": "Table", "details": {"name": "<t>"}}``);
    - on 3.1, for a ``LET`` inside a block, a ``ThrownError`` without details whose whole message is
      ``An error occurred: The table '<t>' does not exist``.

    Anything else is ``None``: another error type (2.x reports a ``THROW`` as an ``InternalError``), the sentence
    inside a longer message (a cast or a function error quoting a value the statement read), two prefixes (a
    ``THROW`` inside a block on 3.1). From 3.2 on, a ``THROW`` inside a block gives the very text of 3.1's form,
    which no text can tell apart: the ORM reads a subquery as empty only once the server confirms that the table
    does not exist (:data:`TABLE_PROBE`). The name only chooses which subquery to bind to ``[]``; it is never
    written into a statement.
    """
    if isinstance(exc, NotFoundError):
        match = _MISSING_TABLE.fullmatch(str(exc))
        if match is None or exc.table_name != match.group(1):
            return None
        return match.group(1)
    if isinstance(exc, ThrownError) and exc.details is None:
        message = str(exc)
        if not message.startswith(_THROWN_PREFIX):
            return None
        match = _MISSING_TABLE.fullmatch(message.removeprefix(_THROWN_PREFIX))
        return match.group(1) if match else None
    return None


def knn_needs_an_index(exc: BaseException) -> bool:
    """Whether *exc* is the server's own refusal of a ``<|K,EF|>`` search on a field without a vector index.

    SurrealDB refuses that search from 4.0.1 on. SurrealDB 4.1.0 gives the same refusal for a search in a ``LET``
    inside a block that writes (``UPDATE``/``DELETE``) whose table does not exist (the same ``LET`` before a read, or
    the ``SELECT`` on its own, says that the table does not exist), so this refusal alone never tells a missing table
    from a missing index: the ORM reads a subquery as empty only once the server confirms that its table does not
    exist (:data:`TABLE_PROBE`). Only the server's exact form, as an ``InternalError`` (a ``ServerError`` of kind
    ``Internal``) whose whole message is the refusal, is read.
    """
    return isinstance(exc, ServerError) and exc.kind == "Internal" and _KNN_NEEDS_AN_INDEX.fullmatch(str(exc)) is not None


def _same_value(a: object, b: object) -> bool:
    """Whether two ``variables()`` values bind the same value: the same object, or the same type and equal, recursively.

    Stricter than ``==`` on purpose: the server tells ``1`` from ``true`` (``true = 1`` is false), so ``1`` and
    ``True``, ``[1]`` and ``[True]``, ``{"k": 1}`` and ``{"k": True}`` differ here; so do ``1`` and ``1.0``, which the
    server would compare equal — never guess that two bindings coincide. An ``==`` that raises means "different".
    """
    if a is b:
        return True
    if type(a) is not type(b):
        return False
    try:
        if isinstance(a, list | tuple) and isinstance(b, list | tuple):
            return len(a) == len(b) and all(_same_value(x, y) for x, y in zip(a, b, strict=True))
        if isinstance(a, dict) and isinstance(b, dict):
            return a.keys() == b.keys() and all(_same_value(a[key], b[key]) for key in a)
        if isinstance(a, set | frozenset) and isinstance(b, set | frozenset):
            return {(type(x), x) for x in a} == {(type(x), x) for x in b}
        return bool(a == b)
    except Exception:
        return False


@dataclass(eq=False)
class SubqueryCompiler:
    """What the subqueries of one statement share, for one attempt at compiling it.

    Every field has a default, so ``SubqueryCompiler()`` stands on its own; ``QuerySet`` builds one per statement
    with the outer queryset's model, transaction, ``variables()`` and identity.

    Attributes:
        inline: the sub-SELECTs are written inline instead of bound in ``LET`` s (a live query).
        empty_tables: the tables whose subqueries are bound to ``[]`` (SurrealDB 3.x confirmed they do not exist).
        outer_tx: the outer queryset's transaction; an inner queryset may share it, never have another.
        moment: the moment of an ``as_of()`` read, at which every subquery reads too (``None``: the current state).
        outer_model: the model of the statement (v0.29.0), whose connection every subquery must run on;
            ``None`` checks nothing.
        variables: the statement's ``variables()``: the outer queryset's, then each subquery's, merged.
        lets: the ``LET $_sq<N> = …;`` of the block, innermost first.
        tables: the tables the subqueries read.
        edge_tables: the tables of edge models the subqueries read: the query cache tags such a read (v0.28.0).
        view_tables: the tables of view models the subqueries read: the query cache tags such a read "any table"
            (v0.32.0).
        searched: (table, column) → the field as given, for each ``search()`` condition of the statement's subqueries
            (v0.35.0): the missing-index error names the field, and a live query checks each column's full-text index
            before it starts.
        knn_fields: (table, column) → the field as given, for each ``similar_to()`` of the statement's subqueries:
            the dimension error names the field (v0.36.0).
        knn_prefilter: the statement is for a line below SurrealDB 3 (2.x, the embedded engine): every condition of a
            KNN's ``WHERE`` but an id subquery goes into a ``LET`` id subquery (v0.36.0), and an exact scan's ``LET``
            holds its nearest ranked by distance then id, every condition applied first.
        knn_conditions: a KNN of the statement shares its ``WHERE`` with a condition that is not an id subquery
            (v0.36.0), or is an exact scan (``dist=``): the caller reads the line.
        implicit_order: the statement is ``first()``'s without an order of its own (v0.50.0): in the form for SurrealDB
            3 and later it ends ``ORDER BY id``, below 3 (``knn_prefilter``) it has no ``ORDER BY``: the caller reads
            the line.
        hnsw_let: an HNSW KNN operator (``<|K,EF|>``) of the statement shares its ``WHERE`` with a condition that reads
            a ``LET`` (``id IN $_sq0``…: :func:`reads_a_let`), in the statement itself, in a subquery or in the
            ``SELECT`` of a KNN write's ids (v0.50.0): the caller reads the line.
        top_level: send the ``LET`` s as statements of their own, before the statement (v0.50.0, :meth:`wrap`): set for
            a statement with ``hnsw_let`` on SurrealDB 4.x and later, the embedded engine of SDK 3.0 included, where an
            HNSW search next to the ids of a ``LET`` of a block answers no record.
        warn: emit the warnings of the statement's filter values (a string naming a variable):
            ``False`` when the statement is compiled again for a read that compiled it once (a ``cache()`` miss, a
            re-send for a missing subquery table), so each read warns once (v0.28.1).
        variable_like: the names of the scalar ``str`` filter values that are ``$`` and a variable name
            (``"$x"`` gives ``x``), every subquery's included, in order: ``QuerySet._build_where`` warns for those
            :meth:`names_a_variable` or SurrealDB's session parameters hold once the statement's conditions are
            compiled (v0.28.1).
        _stack: the ids of the querysets being rendered, the outer one first (a queryset cannot be its own subquery).
    """

    inline: bool = False
    empty_tables: frozenset[str] = frozenset()
    outer_tx: Any = None
    moment: datetime | None = None
    outer_model: type | None = None
    variables: dict[str, Any] = field(default_factory=dict)
    lets: list[str] = field(default_factory=list)
    tables: set[str] = field(default_factory=set)
    edge_tables: set[str] = field(default_factory=set)
    view_tables: set[str] = field(default_factory=set)
    searched: dict[tuple[str, str], str] = field(default_factory=dict)
    knn_fields: dict[tuple[str, str], str] = field(default_factory=dict)
    knn_prefilter: bool = False
    knn_conditions: bool = False
    implicit_order: bool = False
    hnsw_let: bool = False
    top_level: bool = False
    warn: bool = True
    variable_like: list[str] = field(default_factory=list)
    _stack: list[int] = field(default_factory=list)

    def names_a_variable(self, name: str) -> bool:
        """Whether *name* is one of the statement's ``variables()`` so far."""
        return name in self.variables

    def merge_variables(self, variables: Mapping[str, Any]) -> None:
        """Add a subquery's ``variables()`` to the statement's, in order.

        A name already bound keeps its value when the new one is the same (:func:`_same_value`).

        Raises:
            ValueError: a name is already bound to another value: the two querysets share one statement.
        """
        for name, value in variables.items():
            if name not in self.variables:
                self.variables[name] = value
            elif not _same_value(self.variables[name], value):
                raise ValueError(variable_clash(name))

    def reference(self, sub: Subquery, counter: int) -> tuple[str, dict[str, Any], int]:
        """Render *sub* for the statement; return what the condition names it by, its values and the next counter.

        The inner queryset is rendered by ``QuerySet._subquery_select()``, its filter values bound from *counter*
        on (one ``$_f<N>`` numbering for the whole statement). Inline (a live query), the sub-SELECT itself is
        returned; otherwise it is bound by a new ``LET $_sq<N> = …;`` and ``$_sq<N>`` returned. The subqueries of
        the inner queryset are rendered while it is, so their ``LET`` s come first: innermost first.

        Raises:
            ValueError: the inner queryset is being rendered already — the outer queryset itself, or a queryset
                that reaches itself through another subquery. Checked before anything else about it.
            SurrealDbError: the inner queryset's model runs on another connection than :attr:`outer_model`,
                checked next; a link the inner queryset follows leads to a model of another connection, checked
                once it is rendered (its ``Q`` objects name their fields then). Its ``fetch()`` is ignored, so it
                follows no link.
        """
        queryset = sub.queryset
        if id(queryset) in self._stack:
            raise ValueError(own_subquery())
        if self.outer_model is not None:
            _routing.check_subquery(self.outer_model, queryset.model)
        self._stack.append(id(queryset))
        try:
            select, values, counter = queryset._subquery_select(self, counter)
        finally:
            self._stack.pop()
        _routing.check_links(queryset.model, sorted(queryset._link_heads))
        if self.inline:
            return select, values, counter
        name = f"{LET_PREFIX}{len(self.lets)}"
        self.lets.append(f"LET ${name} = {select};")
        return f"${name}", values, counter

    def wrap(self, statement: str) -> str:
        """The statement to send: unchanged without subqueries, else the block ``{ LET …; (<statement>) };``.

        With :attr:`top_level` (SurrealDB 4.x, v0.50.0) the ``LET`` s are statements of their own instead, the
        statement after them, in one request: ``BEGIN TRANSACTION; LET …; <statement>; COMMIT TRANSACTION;``, so that
        a ``LET`` that fails leaves the statement without effect, as in the block; inside a transaction (the request
        joins it, or the statement is queued in its batch) without ``BEGIN``/``COMMIT``, the transaction failing as a
        whole. A top-level ``LET`` is scoped to its request: it never reaches the next request of the session or of
        the transaction. A statement whose ``LET`` s all bind :data:`EMPTY` (every subquery table missing) keeps the
        block: there no ``LET`` holds a ``SELECT``, and SurrealDB 4.0 refuses a KNN next to a top-level empty ``LET``
        on a table that does not exist ("no KNN operator found"). :meth:`statement_index` says which result is the
        statement's.
        """
        if not self.lets:
            return statement
        if not self._top_level_form():
            return "{ " + " ".join(self.lets) + f" ({statement.removesuffix(';')}) }};"
        sent = f"{' '.join(self.lets)} {statement.removesuffix(';')};"
        return sent if self.outer_tx is not None else f"BEGIN TRANSACTION; {sent} COMMIT TRANSACTION;"

    def statement_index(self) -> int:
        """Which result of the request :meth:`wrap` built is the statement's: ``0`` for the block and a statement
        without subqueries (the request's only result), else the statement's place after ``BEGIN`` and its ``LET`` s
        (the top-level form, v0.50.0)."""
        if not self._top_level_form():
            return 0
        return len(self.lets) + (0 if self.outer_tx is not None else 1)

    def _top_level_form(self) -> bool:
        """Whether :meth:`wrap` sends the top-level form: :attr:`top_level`, and a ``LET`` that holds a ``SELECT``."""
        return self.top_level and any(not let.endswith(f" = {EMPTY};") for let in self.lets)


def reads_a_let(condition: str) -> bool:
    """Whether the compiled *condition* reads a ``LET`` of the statement (``id IN $_sq0``, ``$_sq1 CONTAINS id``,
    ``($_sq2 != [] AND score > array::first($_sq2))``…, v0.50.0)."""
    return _LET_REFERENCE.search(condition) is not None


class _MissingSubqueryTable(Exception):
    """SurrealDB 3.x said that *table*, which a ``LET`` of the statement reads, does not exist, and confirmed it.

    Raised by ``QuerySet._execute_query()`` from the server's error (:func:`missing_table`), once the server answered
    :data:`TABLE_PROBE` that the table does not exist, and caught by ``QuerySet._run_compiled()``,
    which compiles the statement again with every subquery of that table bound to ``[]`` and sends it again: it
    never reaches the caller.
    """

    def __init__(self, table: str) -> None:
        super().__init__(table)
        self.table = table


def subquery_condition(
    field: str,
    lookup: str,
    op: str,
    sub: Subquery,
    counter: int,
    compiler: SubqueryCompiler | None,
    *,
    view: bool = False,
) -> tuple[str, dict[str, Any], int]:
    """The condition of a filter whose whole value is a subquery: ``(sql, values, next_counter)``.

    ``in``, ``not_in``, ``containsall`` and ``containsany`` (:data:`COLLECTION_LOOKUPS`) compare *field* with all
    the subquery's values (``author IN $_sq0``); ``exact``, ``gt``, ``gte``, ``lt``, ``lte``, ``contains`` and
    ``not_contains`` (:data:`FIRST_VALUE_LOOKUPS`) with its first value, guarded so an empty subquery matches no
    record: ``($_sq0 != [] AND score > array::first($_sq0))``.

    On a view model's id column, ``in`` compiles ``$_sq0 CONTAINS id``: SurrealDB 3.x answers no record to ``id IN``
    on a view table (v0.32.0).

    Args:
        field: the column, already validated and translated.
        lookup: the lookup name.
        op: its SurrealQL operator (``LOOKUP_OPERATORS``).
        sub: the subquery.
        counter: the next ``$_f<N>`` number.
        compiler: the statement's compiler; ``None`` for a ``Q`` compiled on its own.
        view: *field* is the ``id`` column of a materialized view model (v0.32.0), set by
            :func:`utils.build_filter_condition`: ``in`` compiles ``<ref> CONTAINS <field>``.

    Raises:
        ValueError: any other lookup; no compiler; and what :meth:`SubqueryCompiler.reference` raises.
    """
    if lookup not in COLLECTION_LOOKUPS and lookup not in FIRST_VALUE_LOOKUPS:
        raise ValueError(lookup_refused(lookup))
    if compiler is None:
        raise ValueError(outside_a_queryset())
    ref, values, counter = compiler.reference(sub, counter)
    if view and lookup == "in":
        return f"{ref} CONTAINS {field}", values, counter
    if lookup in COLLECTION_LOOKUPS:
        return f"{field} {op} {ref}", values, counter
    return f"({ref} != [] AND {field} {op} array::first({ref}))", values, counter


# --- the texts of the errors ----------------------------------------------------------------------


def not_a_queryset(value: object) -> str:
    """The refusal of a ``Subquery()`` given something other than a QuerySet."""
    return f"Subquery() takes a QuerySet (Model.objects()...), not {type(value).__name__}"


def lookup_refused(lookup: str) -> str:
    """The refusal of a lookup that can take no subquery (``isnull``, the text and the spatial lookups)."""
    return (
        f"'{lookup}' cannot take a subquery: in, not_in, containsall and containsany compare with all its values; "
        "exact, gt, gte, lt, lte, contains and not_contains with its first value"
    )


def own_subquery() -> str:
    """The refusal of a queryset that is, directly or through another subquery, its own subquery."""
    return "A queryset cannot be its own subquery: build the inner queryset with a new Model.objects() call."


def clauses_refused(offenders: list[str]) -> str:
    """The refusal of an inner queryset with clauses a subquery cannot honour (*offenders*, sorted)."""
    return (
        f"A subquery cannot honour {', '.join(offenders)}: it gives the outer filter one list of values, SELECT VALUE "
        "<one field>. Drop the clause; filter(), Q, nearby(), select() of one field, order_by(), limit(), offset() "
        "and variables() are supported."
    )


def moment_refused() -> str:
    """The refusal of an inner queryset with an ``as_of()`` moment of its own."""
    return (
        "A subquery reads at the moment of the queryset that uses it: call as_of() on the outer queryset, not on the subquery."
    )


def transaction_refused() -> str:
    """The refusal of an inner queryset with a transaction that is not the outer queryset's."""
    return (
        "A subquery runs inside the statement of the queryset that uses it, so it cannot have a transaction of its "
        "own: build it with the same objects(tx=) as the outer queryset, or with none."
    )


def variable_clash(name: str) -> str:
    """The refusal of a subquery whose ``variables()`` binds a name the statement already binds to another value."""
    return (
        f"The subquery binds ${name} to another value than the queryset that uses it; they share one statement: "
        "rename one of the variables()."
    )


def outside_a_queryset() -> str:
    """The refusal of a subquery in a ``Q`` (or ``build_filter_condition``) compiled with no statement to bind it in."""
    return (
        "A subquery compiles only inside a QuerySet (filter(), get_or_create(), live()...), which binds it in the "
        "statement it sends; Q.to_sql() alone cannot."
    )


def criterion_written(field: str) -> str:
    """The refusal of a ``get_or_create()``/``update_or_create()`` ``exact`` criterion whose value is a subquery."""
    return (
        f"Cannot create a record from the subquery given for '{field}': a subquery is a filter whose values only the "
        f"database knows. Use a lookup such as {field}__in, and pass the value to write in defaults=."
    )


def default_written(method: str, key: str) -> str:
    """The refusal of a ``defaults=`` value of *method* (``get_or_create`` or ``update_or_create``) that is a subquery."""
    return f"{method}(defaults=) cannot write the subquery given for '{key}': a subquery is a filter value, not data."


def value_written(field: str) -> str:
    """The refusal of a ``bulk_update()`` value that is a subquery."""
    return (
        f"bulk_update() writes its values as data; '{field}' got a subquery, which is a filter value: filter() with it "
        "and pass the value to write."
    )


def live_table_missing(table: str, exc: BaseException) -> str:
    """The error when SurrealDB 3.x says that *table*, which a live query's subquery reads, does not exist (*exc*)."""
    return (
        f"Cannot start a live query whose subquery reads {table!r}: the table does not exist. SurrealDB 3.x evaluates "
        "the subquery on every change and would silently never notify (2.x reads a missing table as empty). Create "
        f"it first, e.g. DEFINE TABLE {table} SCHEMALESS. Server said: {exc}"
    )


def reserved_alias() -> str:
    """The refusal of an inner ``order_by()`` that names ``_sqv`` (or a path under it) where the ordered form selects
    its alias."""
    return (
        f"'{VALUE_ALIAS}' names the values of an ordered subquery: a subquery can order by the column {VALUE_ALIAS} "
        f"only when it selects {VALUE_ALIAS} itself, and never by a path under it such as {VALUE_ALIAS}.x."
    )


def inside_a_list(field: str, lookup: str) -> str:
    """The refusal of a subquery given as an item of a list instead of as the whole value of a lookup."""
    return f"'{lookup}' takes a subquery as its whole value, not inside a list: {field}__{lookup}=Subquery(...)"
