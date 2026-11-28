"""The SDK call frontier (v0.50.0): every call the ORM makes to an SDK client goes through this module.

The ORM's *imports* of the SDK go through ``_sdk.py``; its *calls* go through here. Each function takes the SDK client
as its first argument, makes one SDK call, awaits the builder it returns once, and passes the result through
``normalize()`` — the only place SDK values become ORM values. ``tests/test_sdk_frontier.py`` fails on an SDK data call
made anywhere else in the package, and ``tests/_frontier_spy.py`` on one made at run time.

What changed with the official SDK 3.0, and how this module keeps the ORM's semantics:

- ``query()`` resolves to one result per statement, and a failing statement raises even when it is not the first.
  ``query()`` here returns the first statement's result (``None`` for an empty result list), as the ORM's internal
  single-statement calls expect; ``query_all()`` returns them all.
- ``query_all_tolerant()`` (v0.50.0) is ``query_all()`` where a failing statement the caller accepts (a missing table
  read, for ``QuerySet.query()``) answers ``[]`` instead of failing the whole request, as on SurrealDB 2.x.
- ``query_at()`` (v0.50.0) reads one statement's result of a request of several, through ``query_raw()``, and raises
  the error of the statement that failed rather than the "not executed" of the statements of its transaction: the
  form a statement whose subqueries go before it, as statements of their own, is sent on SurrealDB 4.x.
- The data methods return awaitable builders. Each function awaits its builder exactly once.
- ``merge()``, ``patch()`` and ``insert_relation()`` are gone from the SDK clients: they are ``update(target).merge()``,
  ``update(target).patch()`` and ``insert(table, data, relation=True)``. A missing record still answers ``None``.
- A ``str`` target is always a table name for the SDK (``"t:1"`` is the table ``t:1``): a ``str`` given here is wrapped
  in ``Table``; a record is a ``RecordID``.
- ``txn_id`` (an interactive transaction's id) is passed only when given: the SDK's HTTP methods have no such keyword,
  and no ORM path gives one to an HTTP client (transactions over HTTP are buffered).

Errors (v0.50.0): the SDK's transport and response errors reach the ORM's callers as ``SurrealDbConnectionError``,
chained to the SDK's error (``__cause__``). ``ConnectionUnavailableError`` (the connection is gone or could not be
reached) and any other ``TransportError`` are retryable, but for an ``HttpStatusError`` other than 408, 429, 502, 503 or
504 (the server's own refusal); ``TransportTimeoutError`` (a deadline set with
``get_client().timeout(…)``) and ``UnexpectedResponseError`` (a response the SDK cannot read) are not. Server errors
(``ServerError`` and its subclasses) pass through unchanged. Every SDK call is made by ``_sdk_call(client, op)``
(v0.51.0), which maps these errors, sets ``may_have_run`` (the request was handed to the transport and its answer
never came: a lost connection or a deadline after the request was let through, or over HTTP after the client
connected) and counts the call on its client while it runs (``in_flight()``).

Retired clients (v0.50.0): SDK 3.0's WebSocket client opens a new socket on any request made once its socket is gone,
and that socket carries none of the session the ORM set up (namespace, database, stored session). ``retire()`` makes a client
the ORM no longer serves refuse every request instead (``SurrealDbConnectionError``), then closes it;
``refuse_on_drop()`` does the refusing part as soon as a client's connection drops, before the ORM has replaced it. A
refusal caused by a drop is retryable (the retry runs on a new client of the ORM's, as in v0.40.3); a deliberate one
(``close_connection()``, new settings, a closed loop, an unsupported server) is not, and replaces a drop's.

Shared clients (v0.51.0): the configured user is signed in by the SDK itself, from the credentials the connection
manager gives the client (its ``auth=``), and renewed by it. Each shared WebSocket client carries a guard
(:func:`guard`): when its reader stops and nothing replays the connection, the client refuses every request at once,
including one that was already inside ``connect()``. Each shared client keeps a :class:`ClientState`: the settings
epoch it was built under and the identity the manager last put on it.

``normalize()`` maps the SDK 3.0 values the ORM reads differently: SurrealDB's ``NULL`` (the SDK's ``Null``) is
``None``, a native set (``SurrealSet``) is a ``set`` — a ``list`` when a ``set`` would lose an item — and an open range
bound is ``None``. Everything else, ``PreciseDatetime`` included, is returned as the SDK gives it.

Internal: not exported, not part of the public API. ``SurrealDBConnectionManager.get_client()`` still returns the raw SDK
client; code that calls it directly gets the SDK's own semantics.
"""

import asyncio
import contextlib
import contextvars
import copy
import weakref
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar
from uuid import UUID

from ._sdk import (
    ConnectionUnavailableError,
    HttpStatusError,
    Null,
    RecordID,
    SdkAsyncHttpConnection,
    SdkAsyncWsConnection,
    SdkRange,
    ServerError,
    SurrealSet,
    Table,
    Tokens,
    TransportError,
    TransportTimeoutError,
    UnexpectedResponseError,
    parse_query_error,
    parse_rpc_error,
)
from .exceptions import SurrealDbConnectionError, SurrealDbError
from .resilience import IdentityStamp, StampKind

__all__ = [
    "ClientState",
    "connection_error",
    "create",
    "delete",
    "guard",
    "in_flight",
    "insert",
    "insert_relation",
    "merge",
    "normalize",
    "note_identity",
    "patch",
    "query",
    "query_all",
    "query_all_tolerant",
    "query_at",
    "query_raw",
    "refresh",
    "is_retired",
    "refuse",
    "refuse_on_drop",
    "retire",
    "select",
    "state_of",
    "track",
    "update",
    "upsert",
    "wait_idle",
]

#: A CRUD target: a record, a whole table, or a table name (wrapped in ``Table``).
Target = RecordID | Table | str


def _target(target: Any) -> Any:
    """*target* as the SDK must receive it: a ``str`` is a table name, wrapped in ``Table``."""
    return Table(target) if isinstance(target, str) else target


def _txn(txn_id: UUID | None) -> dict[str, Any]:
    """The ``txn_id`` keyword, only when one is given."""
    return {} if txn_id is None else {"txn_id": txn_id}


_T = TypeVar("_T")

#: Whether the request of the frontier call running in this context was let through to the transport: set ``False``
#: by :func:`_sdk_call` before its SDK call, read by that same call when the SDK raises (``may_have_run``).
# TODO(Task 8): nothing sets it to True on a WebSocket client yet, so a WebSocket request caught by a drop still
# reports may_have_run=False.
_reached_transport: contextvars.ContextVar[bool] = contextvars.ContextVar("_reached_transport", default=False)

#: The frontier calls in progress on each client (:func:`in_flight`); a client with none has no entry.
_IN_FLIGHT: weakref.WeakKeyDictionary[Any, int] = weakref.WeakKeyDictionary()


def in_flight(client: Any) -> int:
    """How many frontier calls are in progress on *client*.

    Counts the calls made through this module only, never the SDK calls an application makes itself on a client it
    got from ``get_client()``. ``0`` for a client that cannot be weakly referenced (never counted).
    """
    try:
        return _IN_FLIGHT.get(client, 0)
    except TypeError:
        return 0


def _count(client: Any, delta: int) -> None:
    """Add *delta* to *client*'s in-flight count (a client that cannot be weakly referenced is not counted)."""
    try:
        count = _IN_FLIGHT.get(client, 0) + delta
        if count > 0:
            _IN_FLIGHT[client] = count
        else:
            _IN_FLIGHT.pop(client, None)
    except TypeError:
        return


async def _sdk_call(client: Any, op: Callable[[Any], Awaitable[_T]]) -> _T:
    """Run the SDK call ``op(client)``: counted in :func:`in_flight` while it runs, its transport and response errors
    re-raised as ``SurrealDbConnectionError`` (see the module docstring), ``may_have_run`` set.

    *op* takes the client, so that the same call can be made on another one.
    """
    reached = _reached_transport.set(False)
    _count(client, 1)
    try:
        return await op(client)
    except (TransportError, UnexpectedResponseError) as exc:
        raise connection_error(exc, may_have_run=_may_have_run(client, exc)) from exc
    finally:
        _count(client, -1)
        _reached_transport.reset(reached)


#: aiohttp's errors for a request that never reached the server (no connection was made), matched by name in the MRO
#: of the SDK error's cause: the ORM does not import aiohttp.
_NEVER_CONNECTED = frozenset({"ClientConnectorError", "ConnectionTimeoutError"})


def _may_have_run(client: Any, exc: BaseException) -> bool:
    """Whether the request whose SDK call raised *exc* may have run on the server.

    Only a lost connection (``ConnectionUnavailableError``) or a deadline that passed (``TransportTimeoutError``) can
    leave a request without its answer. Over HTTP, the request was sent unless the client never connected (the SDK
    error's cause is one of :data:`_NEVER_CONNECTED`); otherwise, it was sent when the call let it through to the
    transport (:data:`_reached_transport`). An HTTP status (a 401 included) is the answer to the request.
    """
    if not isinstance(exc, ConnectionUnavailableError | TransportTimeoutError):
        return False
    if SdkAsyncHttpConnection is not None and isinstance(client, SdkAsyncHttpConnection):
        cause = exc.__cause__
        return cause is None or not any(klass.__name__ in _NEVER_CONNECTED for klass in type(cause).__mro__)
    return _reached_transport.get()


#: The HTTP statuses that say the request may succeed if sent again: a timeout, a rate limit, a gateway or a server
#: that is not available. Every other status is the server's answer to this request.
_RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 502, 503, 504})


def connection_error(exc: BaseException, *, may_have_run: bool = False) -> SurrealDbConnectionError:
    """The ``SurrealDbConnectionError`` an SDK transport or response error becomes, ``retryable`` and *may_have_run*
    set.

    Retryable: a connection that is gone or could not be reached (``ConnectionUnavailableError`` and the other
    ``TransportError``s), and an HTTP answer of a gateway or a busy server (``HttpStatusError`` 408, 429, 502, 503,
    504). Not retryable: a deadline that passed (``TransportTimeoutError``), a response the SDK cannot read
    (``UnexpectedResponseError``) or any other HTTP status, a refusal such as a revoked token's 401 — the same request
    would meet the same answer.
    """
    error = SurrealDbConnectionError(str(exc))
    retryable = isinstance(exc, TransportError) and not isinstance(exc, TransportTimeoutError)
    if isinstance(exc, HttpStatusError):
        retryable = exc.status in _RETRYABLE_HTTP_STATUSES
    error.retryable = retryable
    error.may_have_run = may_have_run
    return error


# --- sessions -------------------------------------------------------------------------------------


async def refresh(client: Any, access: str, refresh_token: str) -> Any:
    """Exchange the pair (*access*, *refresh_token*) for a new one on *client*: the SDK's ``Tokens``.

    Only the connection manager's renewal of the stored session calls it, on a short-lived anonymous client, so no
    shared client ever holds a refresh token. The refresh token is spent once the server answers.
    """
    return await _sdk_call(client, lambda c: c.refresh(Tokens(access=access, refresh=refresh_token)))


# --- queries --------------------------------------------------------------------------------------


async def query(client: Any, sql: str, variables: dict[str, Any] | None = None, *, txn_id: UUID | None = None) -> Any:
    """The first statement's result, normalised (``None`` when the server answered no statement).

    A failing statement raises, even when it is not the first (SDK 3.0).
    """
    results = await _sdk_call(client, lambda c: c.query(sql, variables, **_txn(txn_id)))
    return normalize(results[0]) if results else None


async def query_all(client: Any, sql: str, variables: dict[str, Any] | None = None, *, txn_id: UUID | None = None) -> list[Any]:
    """One normalised result per statement."""
    results = await _sdk_call(client, lambda c: c.query(sql, variables, **_txn(txn_id)))
    return [normalize(result) for result in results]


async def query_at(
    client: Any, sql: str, variables: dict[str, Any] | None = None, *, index: int, txn_id: UUID | None = None
) -> Any:
    """Statement *index*'s result, normalised (``None`` past the last), of a request of several statements: a statement
    whose subqueries are sent as statements of their own before it, in ``BEGIN … COMMIT`` outside a transaction
    (``SubqueryCompiler.wrap()``, SurrealDB 4.x).

    One ``query_raw()`` request. A failing statement raises the SDK's error for it, as ``query()`` raises it: the
    first failing statement's, except that a statement SurrealDB reports as not executed because another failed
    (``details.kind`` ``NotExecuted``) gives way to the one that failed — ``query()`` would raise the first ``LET``'s
    "not executed". A query the server refuses as a whole raises the SDK's error for it.
    """
    raw = await query_raw(client, sql, variables, txn_id=txn_id)
    if raw.get("error") is not None:
        raise parse_rpc_error(raw["error"])
    statements = [statement for statement in raw.get("result") or [] if isinstance(statement, dict)]
    failed = [statement for statement in statements if statement.get("status") == "ERR"]
    if failed:
        raise parse_query_error(next((statement for statement in failed if not _not_executed(statement)), failed[0]))
    return statements[index].get("result") if index < len(statements) else None


async def query_all_tolerant(
    client: Any,
    sql: str,
    variables: dict[str, Any] | None = None,
    *,
    empty: Callable[[ServerError], bool],
    txn_id: UUID | None = None,
) -> list[Any]:
    """One normalised result per statement, as ``query_all()``, except that a failing statement whose error *empty*
    accepts answers ``[]``.

    One ``query_raw()`` request: SDK 3.0's ``query()`` raises for any failing statement and loses the results of the
    others. Any other failing statement raises its SDK error, as ``query_at()`` does (the first one that failed, a
    statement of an aborted transaction that did not run giving way to the one that failed). The tolerance never
    covers a cancelled transaction: when a statement of the response did not run because another failed, even a
    failure *empty* accepts, the query raises ``SurrealDbError`` naming the cancelled transaction and quoting the
    server's message for the statement that failed (chained to its SDK error), so that no write is silently lost. A
    query the server refuses as a whole raises the SDK's error for it.
    """
    raw = await query_raw(client, sql, variables, txn_id=txn_id)
    if raw.get("error") is not None:
        raise parse_rpc_error(raw["error"])
    statements = [statement for statement in raw.get("result") or [] if isinstance(statement, dict)]
    results: list[Any] = []
    refused: list[ServerError] = []
    for statement in statements:
        if statement.get("status") != "ERR":
            results.append(statement.get("result"))
            continue
        results.append([])
        if _not_executed(statement):
            continue
        error = parse_query_error(statement)
        if not empty(error):
            refused.append(error)
    if refused:
        raise refused[0]
    cancelled = [statement for statement in statements if statement.get("status") == "ERR" and _not_executed(statement)]
    cause = next(
        (statement for statement in statements if statement.get("status") == "ERR" and not _not_executed(statement)),
        None,
    )
    if cancelled and cause is not None:
        # An accepted failure cancelled its transaction: the statements that did not run (writes included) are lost,
        # which SurrealDB reports as an error. Not the SDK's NotFoundError, which callers read as an empty table.
        message = str(cause.get("result") or "").strip()
        raise SurrealDbError(f"The transaction was cancelled: {message}") from parse_query_error(cause)
    if not any(statement.get("status") == "ERR" and not _not_executed(statement) for statement in statements):
        # Only "not executed" failures and nothing that failed: raise the first, as query() would.
        failed = [statement for statement in statements if statement.get("status") == "ERR"]
        if failed:
            raise parse_query_error(failed[0])
    return results


#: What SurrealDB answers for a statement of a failed transaction that did not run (some servers give no ``details``).
_NOT_EXECUTED = "The query was not executed due to a failed transaction"


def _not_executed(statement: dict[str, Any]) -> bool:
    """Whether the failed *statement* only did not run because another statement of its transaction failed."""
    details = statement.get("details")
    if isinstance(details, dict) and details.get("kind") == "NotExecuted":
        return True
    return str(statement.get("result") or "").strip().rstrip(".") == _NOT_EXECUTED


async def query_raw(
    client: Any, sql: str, variables: dict[str, Any] | None = None, *, txn_id: UUID | None = None
) -> dict[str, Any]:
    """The server's response envelope (``{"result": [{"status", "result", "time", …}]}`` or ``{"error": …}``), normalised."""
    response = await _sdk_call(client, lambda c: c.query_raw(sql, variables, **_txn(txn_id)))
    raw: dict[str, Any] = normalize(response)
    return raw


# --- CRUD -----------------------------------------------------------------------------------------


async def select(client: Any, target: Target, *, txn_id: UUID | None = None) -> Any:
    """A record (``dict``, or ``None`` when it does not exist) or a table's records (``list``)."""
    result = await _sdk_call(client, lambda c: c.select(_target(target), **_txn(txn_id)))
    return normalize(result)


async def create(client: Any, target: Target, data: Any, *, txn_id: UUID | None = None) -> Any:
    """``CREATE``: the new record, or a list of records for a table target."""
    result = await _sdk_call(client, lambda c: c.create(_target(target), data, **_txn(txn_id)))
    return normalize(result)


async def update(client: Any, target: Target, data: Any, *, txn_id: UUID | None = None) -> Any:
    """``UPDATE … CONTENT``: replaces the record(s) with *data*.

    A field missing from *data* is removed, as with SDK 2.0's ``update()`` (measured on SurrealDB 2.x, 3.x and 4.x).
    """
    result = await _sdk_call(client, lambda c: c.update(_target(target), data, **_txn(txn_id)))
    return normalize(result)


async def upsert(client: Any, target: Target, data: Any, *, txn_id: UUID | None = None) -> Any:
    """``UPSERT … CONTENT``: creates or replaces the record(s)."""
    result = await _sdk_call(client, lambda c: c.upsert(_target(target), data, **_txn(txn_id)))
    return normalize(result)


async def merge(client: Any, target: Target, data: Any, *, txn_id: UUID | None = None) -> Any:
    """``UPDATE … MERGE``: SDK 3.0's ``update(target).merge(data)``; ``None`` for a missing record."""
    result = await _sdk_call(client, lambda c: c.update(_target(target), **_txn(txn_id)).merge(data))
    return normalize(result)


async def patch(client: Any, target: Target, ops: list[Any], *, txn_id: UUID | None = None) -> Any:
    """``UPDATE … PATCH`` (JSON Patch *ops*): SDK 3.0's ``update(target).patch(ops)``; ``None`` for a missing record."""
    result = await _sdk_call(client, lambda c: c.update(_target(target), **_txn(txn_id)).patch(ops))
    return normalize(result)


async def insert(client: Any, table: str | Table, data: Any, *, txn_id: UUID | None = None) -> list[Any]:
    """``INSERT INTO``: the inserted records, always a list."""
    result = await _sdk_call(client, lambda c: c.insert(_target(table), data, **_txn(txn_id)))
    rows: list[Any] = normalize(result)
    return rows


async def insert_relation(client: Any, table: str | Table, data: Any, *, txn_id: UUID | None = None) -> list[Any]:
    """``INSERT RELATION INTO``: SDK 3.0's ``insert(table, data, relation=True)``; the edges, always a list."""
    result = await _sdk_call(client, lambda c: c.insert(_target(table), data, relation=True, **_txn(txn_id)))
    rows: list[Any] = normalize(result)
    return rows


async def delete(client: Any, target: Target, *, txn_id: UUID | None = None) -> Any:
    """``DELETE``: the deleted record(s)."""
    result = await _sdk_call(client, lambda c: c.delete(_target(target), **_txn(txn_id)))
    return normalize(result)


# --- retired clients ------------------------------------------------------------------------------


#: How long ``retire()`` waits for the SDK's ``close()``.
_CLOSE_TIMEOUT = 2.0


def is_retired(client: Any) -> bool:
    """Whether *client* refuses every request (:func:`refuse`)."""
    connect = getattr(client, "__dict__", {}).get("connect")
    return getattr(connect, "_orm_refusal", None) is not None


def _refusal_is_retryable(client: Any) -> bool:
    """Whether the refusal installed on *client* is a drop's (retryable)."""
    connect = getattr(client, "__dict__", {}).get("connect")
    return bool(getattr(connect, "_orm_retryable", False))


def refuse(client: Any, reason: str, *, retryable: bool = False) -> None:
    """Make every further request on the WebSocket *client* raise ``SurrealDbConnectionError(reason)``.

    Every request path of SDK 3.0's WebSocket client starts with ``connect()``, which opens a new, anonymous socket
    when the old one is gone. The instance's ``connect`` is replaced by one that raises instead, so the client can
    never open a socket again. ``retryable`` is the error's flag: ``True`` for a drop (:func:`refuse_on_drop`), whose
    retry runs on a new client of the ORM's; ``False`` for a deliberate retirement. Idempotent: the first reason
    stays, except that a deliberate refusal replaces a drop's (D19 as amended, 2026-11-06), so a client closed on
    purpose after it dropped is not retried. Not for HTTP clients: they hold no socket, their requests never call
    ``connect()``, and a kept one sends the token it had (measured, SDK 3.0.0), as with SDK 2.0; nor for the embedded
    engine, which has no socket either.
    """
    if SdkAsyncWsConnection is None or not isinstance(client, SdkAsyncWsConnection):
        return
    if is_retired(client) and (retryable or not _refusal_is_retryable(client)):
        return

    async def _refuse(*args: Any, **kwargs: Any) -> None:
        error = SurrealDbConnectionError(reason)
        error.retryable = retryable
        raise error

    # The closure holds the reason, never the client: no reference cycle.
    _refuse._orm_refusal = reason  # type: ignore[attr-defined]
    _refuse._orm_retryable = retryable  # type: ignore[attr-defined]
    client.connect = _refuse  # type: ignore[method-assign]


def refuse_on_drop(client: Any, reason: str) -> None:
    """:func:`refuse` *client*, retryable, as soon as its WebSocket's reader stops (a drop, or a close).

    A request made on the client between the drop and the ORM replacing it (a reference kept by the application, an
    open interactive transaction) then fails instead of reconnecting anonymously; the failure is retryable, since the
    ORM itself carries on with a new client. A no-op for a client with no reader.
    """
    task = getattr(client, "recv_task", None)
    if not isinstance(task, asyncio.Task):
        return
    # A weak reference: the reader's callback must not keep a client the ORM let go of alive.
    held = weakref.ref(client)

    def _on_done(_task: asyncio.Task[Any]) -> None:
        dropped = held()
        if dropped is not None:
            refuse(dropped, reason, retryable=True)

    task.add_done_callback(_on_done)


class ClientState:
    """What the connection manager knows of one of its shared server clients (v0.51.0): the settings epoch it was
    built under and the identity it last put on it.

    Kept on the client (``client._orm_state`` for HTTP, the :class:`_Guard` on ``client._orm_guard`` for WebSocket).
    It holds hashes and the configured user's name only, never a token or a password.

    :param epoch: the connection's settings epoch when the client was built.
    """

    def __init__(self, *, epoch: int) -> None:
        self.epoch = epoch
        #: What the manager last put on the client (``None`` until it stamps it).
        self.kind: StampKind | None = None
        #: The manager's last stamp of the client.
        self.stamp: IdentityStamp | None = None
        #: The identity the server must confirm for the client: a hashed identity key for a session, or
        #: ``("configured", user)`` for the configured identity.
        self.expected: str | tuple[str, str | None] | None = None


class _Guard(ClientState):
    """The per-client state of a shared WebSocket client (:func:`guard`).

    Holds a weak reference to its client, so the client's listeners and its ``connect()`` replacement never keep it
    alive.
    """

    def __init__(self, client: Any, *, sdk_reconnect: bool, epoch: int, dropped: str) -> None:
        super().__init__(epoch=epoch)
        self._client = weakref.ref(client)
        self.sdk_reconnect = sdk_reconnect
        self.dropped = dropped
        #: How many times the client's reader stopped (a drop or a close).
        self.drops = 0
        #: The reconnect generation: how many reconnects the SDK started.
        self.generation = 0
        #: Whether the SDK started a reconnect it has not finished.
        self.reconnecting = False
        #: Internal observers of the client's status events, called with the event's name once the guard handled it.
        self.observers: list[Callable[[str], None]] = []

    def _notify(self, event: str) -> None:
        for observer in list(self.observers):
            with contextlib.suppress(Exception):
                observer(event)

    def on_reconnecting(self) -> None:
        """The SDK's ``reconnecting`` event: the reader stopped and the SDK replays the session."""
        self.drops += 1
        self.generation += 1
        self.reconnecting = True
        self._notify("reconnecting")

    def on_connected(self, *_version: Any) -> None:
        """The SDK's ``connected`` event."""
        self.reconnecting = False
        self._notify("connected")

    def on_disconnected(self) -> None:
        """The SDK's ``disconnected`` event: the reader stopped (or the client closed), or the SDK gave up."""
        self.drops += 1
        client = self._client()
        if client is not None and (not self.sdk_reconnect or self.reconnecting):
            # Nothing will replay this connection: the client refuses every request from now on, before any of them
            # can be sent on a connection the ORM did not set up. A deliberate retirement keeps its reason.
            refuse(client, self.dropped, retryable=True)
        self.reconnecting = False
        self._notify("disconnected")


def guard(client: Any, *, sdk_reconnect: bool, epoch: int, dropped: str) -> _Guard | None:
    """Install the connection manager's guard on the shared WebSocket *client* (v0.51.0), before its ``connect()``.

    The guard counts the times the client's reader stops. When nothing will replay the connection (the SDK's
    reconnect is off, or it gave up), the client refuses every request from then on (:func:`refuse`, retryable,
    *dropped*), at once, in the SDK's own event. Its ``connect()``, which every request of the SDK goes through, is
    replaced on the instance: a request that was already inside ``connect()`` when the reader stopped raises that
    refusal instead of being let through, so nothing is sent on a connection the ORM did not set up.

    A no-op for an object that is not an SDK WebSocket client (fakes, HTTP, the embedded engine), like
    :func:`refuse`.

    :param sdk_reconnect: whether the client was built with the SDK's reconnect on.
    :param epoch: the connection's settings epoch the client is built under.
    :param dropped: the text of the refusal of a dropped client.
    :return: the guard, or ``None`` when none was installed.
    """
    if SdkAsyncWsConnection is None or not isinstance(client, SdkAsyncWsConnection):
        return None
    state = _Guard(client, sdk_reconnect=sdk_reconnect, epoch=epoch, dropped=dropped)
    client._orm_guard = state  # type: ignore[attr-defined]
    client.subscribe("reconnecting", state.on_reconnecting)
    client.subscribe("connected", state.on_connected)
    client.subscribe("disconnected", state.on_disconnected)
    # The class's connect, called with the client: a bound method kept here would keep the client alive.
    original = type(client).connect
    held = state._client

    async def gated(url: str | None = None) -> None:
        while True:
            target = held()
            if target is None:  # pragma: no cover - the caller holds the client
                return
            seen = state.drops
            await original(target, url)
            if state.drops == seen:
                return
            # The reader stopped while the request was inside connect(): it is not let through as it is.
            if is_retired(target):
                await target.connect(url)  # the refusal: raises, nothing is sent
            del target

    client.connect = gated  # type: ignore[method-assign]
    return state


def state_of(client: Any) -> ClientState | None:
    """The :class:`ClientState` the connection manager keeps on *client*, or ``None``."""
    attributes = getattr(client, "__dict__", {})
    found = attributes.get("_orm_guard") or attributes.get("_orm_state")
    return found if isinstance(found, ClientState) else None


def track(client: Any, *, epoch: int) -> ClientState | None:
    """Give the shared HTTP *client* its :class:`ClientState` (v0.51.0); a no-op for any other object."""
    if SdkAsyncHttpConnection is None or not isinstance(client, SdkAsyncHttpConnection):
        return None
    state = ClientState(epoch=epoch)
    client._orm_state = state  # type: ignore[attr-defined]
    return state


def note_identity(client: Any, stamp: IdentityStamp, expected: str | tuple[str, str | None]) -> None:
    """Record on *client*'s state the identity the connection manager just put on it, in the same synchronous step
    as the identity call. A no-op for a client without a state."""
    state = state_of(client)
    if state is not None:
        state.kind, state.stamp, state.expected = stamp.kind, stamp, expected


#: How often :func:`wait_idle` looks at a client's in-flight count, in seconds.
_IDLE_POLL = 0.02


async def wait_idle(client: Any, timeout: float) -> None:
    """Wait until no frontier call is in progress on *client* (:func:`in_flight`), at most *timeout* seconds."""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(timeout):
            while in_flight(client):
                await asyncio.sleep(_IDLE_POLL)


async def retire(client: Any, reason: str, *, retryable: bool = False) -> None:
    """Make *client* refuse every further request with ``reason`` (:func:`refuse`), then close it.

    ``retryable=True`` for a client given up because its connection dropped; a deliberate retirement (the default)
    replaces a drop's refusal already installed. The refusal is installed **before** ``close()``: SDK 3.0's
    ``close()`` never reaches ``connect()`` (``tests/test_identity_sdk3.py::TestSdkLayout`` pins it), so the close
    cannot meet the refusal. The close waits at most two seconds, and what it raises is suppressed: the client is being
    given up either way.
    """
    refuse(client, reason, retryable=retryable)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(client.close(), _CLOSE_TIMEOUT)


# --- values ---------------------------------------------------------------------------------------


def normalize(value: Any) -> Any:
    """*value* as the ORM reads it: SDK 3.0's ``Null`` → ``None``, ``SurrealSet`` → ``set``, open range bound → ``None``.

    Pure: the input is never changed, and the very object comes back when nothing in it changes. Descends into
    ``dict`` and ``list`` (a changed one comes back as a plain ``dict``/``list``). A native set is a ``set`` of its
    normalised items, or a ``list`` of them when an item is unhashable or when two items are equal in Python (``1``
    and ``True``): the server keeps both, a ``set`` would drop one. A ``Range`` with a ``Null`` side comes back as a
    copy with ``None`` on that side. Every other value (``PreciseDatetime``, ``Duration``, ``RecordID``, geometries,
    ``Decimal``, ``UUID``…) is returned as it is.
    """
    if value is Null:
        return None
    if isinstance(value, SurrealSet):
        return _set_of([normalize(item) for item in value])
    if isinstance(value, dict):
        changed = False
        out: dict[Any, Any] = {}
        for key, item in value.items():
            new = normalize(item)
            changed = changed or new is not item
            out[key] = new
        return out if changed else value
    if isinstance(value, list):
        items = [normalize(item) for item in value]
        if any(new is not old for new, old in zip(items, value, strict=True)):
            return items
        return value
    if isinstance(value, SdkRange) and (value.begin is Null or value.end is Null):
        # ``Range.__init__`` turns a ``None`` side back into ``Null``: set the sides on a copy instead.
        out_range = copy.copy(value)
        if out_range.begin is Null:
            out_range.begin = None
        if out_range.end is Null:
            out_range.end = None
        return out_range
    return value


def _set_of(items: list[Any]) -> set[Any] | list[Any]:
    """*items* as a ``set``, or as a ``list`` when a ``set`` would drop one (unhashable, or equal in Python)."""
    try:
        out = set(items)
    except TypeError:
        return items
    return out if len(out) == len(items) else items
