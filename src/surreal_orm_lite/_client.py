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
connected) and counts the call on its client while it runs (``in_flight()``). A request a shared HTTP client sent
and the server refused with 401 is made once more when the connection renews access (``renew_access``): on a new
client for the configured identity, on the same client once the stored session is renewed; never twice, since a 401
means the server ran nothing.

Retired clients (v0.50.0): SDK 3.0's WebSocket client opens a new socket on any request made once its socket is gone,
and that socket carries none of the session the ORM set up (namespace, database, stored session). ``retire()`` makes a client
the ORM no longer serves refuse every request instead (``SurrealDbConnectionError``), then closes it;
``refuse_on_drop()`` does the refusing part as soon as a client's connection drops, before the ORM has replaced it. A
refusal caused by a drop is retryable (the retry runs on a new client of the ORM's, as in v0.40.3); a deliberate one
(``close_connection()``, new settings, a closed loop, an unsupported server) is not, and replaces a drop's.

Shared clients (v0.51.0): the configured user is signed in by the SDK itself, from the credentials the connection
manager gives the client (its ``auth=``), and renewed by it. Each shared WebSocket client carries a guard
(:func:`guard`). When its reader stops and nothing replays the connection, the client refuses every request at once,
including one that was already inside ``connect()``. When the SDK reconnects it, no request is let through before the
guard's post-reconnect check decided, once per reconnect, that the client still runs as the identity the manager put
on it: an identity the SDK noted that the manager did not put on the client is a loss, and otherwise the server must
confirm the identity (``RETURN $token``). Outside a reconnect, an identity the SDK notes on the client's own session
that the manager did not put there makes the same check decide before the next request, and the configured
credentials never sign in a client that carries, or is being given, another identity. A shared HTTP client sends the
token it holds with each request: one that holds the configured identity's token instead of the session the manager
put on it gets the session back before the request, or the request raises. Each shared client keeps a
:class:`ClientState`: the settings epoch it was built under and the identity the manager last put on it.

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
import enum
import weakref
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, Protocol, TypeVar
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
from .exceptions import SurrealDbConnectionError, SurrealDbError, SurrealORMError
from .resilience import ConnectionStatus, IdentityStamp, StampKind, identity_key, key_hash

__all__ = [
    "ClientState",
    "GuardOwner",
    "Undecided",
    "close_transaction",
    "commit",
    "connection_error",
    "create",
    "delete",
    "event_error",
    "generation",
    "guard",
    "in_flight",
    "insert",
    "insert_relation",
    "merge",
    "normalize",
    "note_identity",
    "open_transaction",
    "open_transactions",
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
    "replays",
    "retire",
    "revoke",
    "select",
    "state_of",
    "status_of",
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
#: by :func:`_sdk_call` before its SDK call, ``True`` by a guarded client's ``connect()`` once it lets the request
#: through (:func:`guard`, same task), read by that same frontier call when the SDK raises (``may_have_run``).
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

    *op* takes the client, so that the same call can be made on another one: a request a shared HTTP client sent and
    the server refused with 401 is made once more, on the client its owner answers (:func:`_replay_target`). A 401
    means the server ran nothing, so the request never runs twice; a second refusal is raised.

    A shared HTTP client sends the token it holds with every request: before the call, that token must be the
    identity the manager put on the client (:func:`_held_identity`).
    """
    await _held_identity(client)
    try:
        return await _sdk_call_once(client, op)
    except SurrealDbConnectionError as refused:
        target = await _replay_target(client, refused)
        if target is None:
            raise
    return await _sdk_call_once(target, op)


async def _sdk_call_once(client: Any, op: Callable[[Any], Awaitable[_T]]) -> _T:
    """:func:`_sdk_call` without the replay of a refused HTTP request."""
    reached = _reached_transport.set(False)
    _count(client, 1)
    try:
        return await op(client)
    except (TransportError, UnexpectedResponseError) as exc:
        raise connection_error(exc, may_have_run=_may_have_run(client, exc)) from exc
    finally:
        _count(client, -1)
        _reached_transport.reset(reached)


#: What a request on a shared HTTP client raises when the identity the manager put on the client could not be put
#: back on it because a connection failed (v0.51.0): nothing was sent.
_NOT_PUT_BACK = "The connection's identity could not be put back on the client; the request was not sent."


async def _held_identity(client: Any) -> None:
    """Before a request on the shared HTTP *client* that carries a session (v0.51.0): when the token the client holds
    is the configured identity rather than that session — an identity the manager did not put on the client — the
    owner puts the session back (``GuardOwner._guard_lost``), or the error it decides is raised and nothing is sent.

    Only the configured identity is compared: a token the application put on the client with the SDK's own calls is
    not the manager's to change. A no-op for every other client.
    """
    state = state_of(client)
    if state is None or isinstance(state, _Guard) or state.kind not in ("stored", "unstored"):
        return
    if not _holds_configured(client, state):
        return
    if state.putting_back is None:
        state.putting_back = asyncio.Lock()
    async with state.putting_back:
        while _holds_configured(client, state):
            owner = state.owner()
            outcome = None if owner is None else await owner._guard_lost(client, state, state.stamp)
            if owner is None or outcome is Undecided.NO_DECISION:
                error = SurrealDbConnectionError(_NOT_PUT_BACK)
                error.retryable = True
                error.may_have_run = False
                raise error
            if isinstance(outcome, BaseException):
                raise _copy_error(outcome)


def _holds_configured(client: Any, state: "ClientState") -> bool:
    """Whether the shared HTTP *client*, stamped with a session, holds the configured identity's token."""
    token = getattr(client, "token", None)
    if state.kind not in ("stored", "unstored") or not isinstance(token, str) or token == state.held_checked:
        return False
    if _is_configured(identity_key(token), state.user):
        return True
    state.held_checked = token  # read once per token: the claims of a token never change
    return False


async def _replay_target(client: Any, refused: SurrealDbConnectionError) -> Any:
    """The client to make a refused request on once more, or ``None`` to raise *refused* (v0.51.0).

    Only an HTTP 401 answered to a shared client whose connection renews its identity (``renew_access``) is replayed:
    its owner (:meth:`GuardOwner._http_refused`) decides by what it put on the client, and may raise instead.
    """
    cause = refused.__cause__
    if not isinstance(cause, HttpStatusError) or cause.status != 401:
        return None
    state = state_of(client)
    if state is None or not state.renew_access:
        return None
    owner = state.owner()
    return None if owner is None else await owner._http_refused(client, state, refused)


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


def event_error(exc: BaseException) -> SurrealORMError:
    """The ORM error an SDK ``"error"`` event's *exc* becomes for the connection's ``on("error")`` listeners, with
    *exc* as its ``__cause__``.

    A transport error or a response the SDK cannot read (a failed reconnect attempt) is a ``SurrealDbConnectionError``
    (:func:`connection_error`), and so is an ``OSError`` (a socket that could not be opened); any other error (the
    server refusing a renewal, a live query not restarted) a ``SurrealDbError`` quoting it. An ORM error is kept.
    """
    if isinstance(exc, SurrealORMError):
        return exc
    error: SurrealORMError
    if isinstance(exc, TransportError | UnexpectedResponseError):
        error = connection_error(exc)
    elif isinstance(exc, OSError):
        error = SurrealDbConnectionError(str(exc))
        error.retryable = True
    else:
        error = SurrealDbError(str(exc))
    error.__cause__ = exc
    return error


# --- sessions -------------------------------------------------------------------------------------


async def refresh(client: Any, access: str, refresh_token: str) -> Any:
    """Exchange the pair (*access*, *refresh_token*) for a new one on *client*: the SDK's ``Tokens``.

    Only the connection manager's renewal of the stored session calls it, on a short-lived anonymous client, so no
    shared client ever holds a refresh token. The refresh token is spent once the server answers.
    """
    return await _sdk_call(client, lambda c: c.refresh(Tokens(access=access, refresh=refresh_token)))


async def revoke(client: Any, access: str, refresh_token: str) -> None:
    """Revoke *refresh_token* (paired with *access*) on *client*, so the server never exchanges it again.

    Only the connection manager's :meth:`~surreal_orm_lite.SurrealDBConnectionManager.revoke_tokens` calls it, on a
    short-lived anonymous client, as :func:`refresh` does.
    """
    await _sdk_call(client, lambda c: c.revoke(Tokens(access=access, refresh=refresh_token)))


# --- interactive transactions ---------------------------------------------------------------------


async def commit(client: Any, txn_id: UUID) -> None:
    """Commit the interactive transaction *txn_id* on *client*.

    A commit caught by a drop raises the retryable ``SurrealDbConnectionError`` with ``may_have_run`` set: the server
    may have committed it.
    """
    await _sdk_call(client, lambda c: c.commit(txn_id))


#: The interactive transactions open on each client, each with the task that opened it (:func:`open_transactions`).
_TRANSACTIONS: weakref.WeakKeyDictionary[Any, weakref.WeakKeyDictionary[Any, asyncio.Task[Any] | None]] = (
    weakref.WeakKeyDictionary()
)


def open_transaction(client: Any, transaction: Any, task: asyncio.Task[Any] | None = None) -> None:
    """Register *transaction*, opened by *task* (the running task by default), as open on *client* until
    :func:`close_transaction`. Neither is kept alive by the registration; a client or a transaction that cannot be
    weakly referenced is not registered."""
    opener = task if task is not None else asyncio.current_task()
    with contextlib.suppress(TypeError):
        _TRANSACTIONS.setdefault(client, weakref.WeakKeyDictionary())[transaction] = opener


def close_transaction(client: Any, transaction: Any) -> None:
    """*transaction* ended: it is no longer open on *client* (a transaction not registered is ignored)."""
    with contextlib.suppress(TypeError):
        registered = _TRANSACTIONS.get(client)
        if registered is not None:
            registered.pop(transaction, None)
            if not registered:
                _TRANSACTIONS.pop(client, None)


def open_transactions(client: Any, *, excluding: asyncio.Task[Any] | None = None) -> int:
    """How many interactive transactions are open on *client*, leaving out those *excluding* opened."""
    try:
        registered = _TRANSACTIONS.get(client)
    except TypeError:
        return 0
    if registered is None:
        return 0
    return sum(1 for opener in list(registered.values()) if excluding is None or opener is not excluding)


def generation(client: Any) -> int | None:
    """The reconnect generation of the guarded WebSocket *client* (how many reconnects the SDK started), or ``None``
    for a client without a guard. An interactive transaction compares it with the one it began under."""
    state = state_of(client)
    return state.generation if isinstance(state, _Guard) else None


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


def refusal(client: Any) -> SurrealDbConnectionError | None:
    """The error the next request on *client* raises once it was retired (:func:`refuse`), else ``None``.

    For a request that was already in flight when the client was retired and that the server still answered: its
    caller can tell that the connection the answer belongs to is gone (v0.51.0).
    """
    connect = getattr(client, "__dict__", {}).get("connect")
    reason = getattr(connect, "_orm_refusal", None)
    if reason is None:
        return None
    error = SurrealDbConnectionError(reason)
    error.retryable = _refusal_is_retryable(client)
    return error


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
    :param owner: the connection manager that built the client (kept as a weak reference).
    :param renew_access: whether the connection renews the client's identity when the server refuses it: an HTTP
        request refused with 401 is then made once more (:func:`_sdk_call`).
    :param user: the configured user's name, for a client the SDK signs in with the configured credentials.
    """

    def __init__(
        self, *, epoch: int, owner: "GuardOwner | None" = None, renew_access: bool = False, user: str | None = None
    ) -> None:
        self.epoch = epoch
        self._owner = None if owner is None else weakref.ref(owner)
        self.renew_access = renew_access
        #: The configured user's name, for a client the SDK signs in with the configured credentials.
        self.user = user
        #: Serialises the putting back of a shared HTTP client's identity (:func:`_held_identity`).
        self.putting_back: asyncio.Lock | None = None
        #: The last token the client held that :func:`_held_identity` found was not the configured identity's.
        self.held_checked: str | None = None
        #: The client opened in place of this one after the server refused its credentials (HTTP 401), while it opens
        #: and once it is open: every request refused on this client is made on that same one.
        self.replacement: asyncio.Future[Any] | None = None
        #: What the manager last put on the client (``None`` until it stamps it).
        self.kind: StampKind | None = None
        #: The manager's last stamp of the client.
        self.stamp: IdentityStamp | None = None
        #: The identity the server must confirm for the client: a hashed identity key for a session, or
        #: ``("configured", user)`` for the configured identity.
        self.expected: str | tuple[str, str | None] | None = None
        #: What the identity calls in progress on the client's own session set (:meth:`claim`): a hashed identity key,
        #: ``None`` for a sign-out, or :data:`_ANY_IDENTITY` when the server's answer decides it.
        self._claims: list[object] = []
        #: The tasks those calls run in, in the same order.
        self._claimants: list[asyncio.Task[Any] | None] = []

    def owner(self) -> "GuardOwner | None":
        """The connection manager that built the client, while it exists."""
        return None if self._owner is None else self._owner()

    @contextlib.contextmanager
    def claim(self, identity: object) -> Iterator[None]:
        """An identity call on the client's own session in progress, setting *identity* (:attr:`_claims`): on a
        WebSocket client, the identity the SDK notes for it is the call's own (:meth:`_Guard.on_auth`). The claim ends
        when the call returns, in the step the manager stamps what it put on the client."""
        task = asyncio.current_task()
        self._claims.append(identity)
        self._claimants.append(task)
        try:
            yield
        finally:
            self._claims.remove(identity)
            self._claimants.remove(task)

    def declines_configured(self) -> bool:
        """Whether the configured credentials of the shared HTTP client refuse to sign it in now: while it carries a
        session, or an identity call is in progress on it in another task. Only the configured identity is theirs to
        put on the client. An identity call's own task is not declined: whatever the configured credentials sign in
        there is done before that call's own request is sent."""
        current = asyncio.current_task()
        return self.kind in ("stored", "unstored") or any(task is not current for task in self._claimants)


#: The statement the guard asks the server after a reconnect, to confirm which identity the client's own session runs
#: as: the claims of the session's token (``NONE`` for no token). A constant with no parameter; it reads no table.
_CONFIRM_IDENTITY = "RETURN $token;"

#: The claims that scope a token to a namespace, a database or an access method: the configured identity has none.
_SCOPE_CLAIMS = frozenset({"NS", "DB", "AC"})


def _is_configured(claims: Any, user: str | None) -> bool:
    """Whether *claims* (a token's, or the server's answer for a session) are the configured identity: the configured
    user, with no namespace, database or access method."""
    return isinstance(claims, dict) and claims.get("ID") == user and not _SCOPE_CLAIMS & claims.keys()


#: The text of :func:`configured_signin_declined`.
_DECLINED = (
    "The configured user's credentials are not used on a client that carries, or is being given, another identity; "
    "the request was not sent."
)


def configured_signin_declined() -> SurrealDbConnectionError:
    """What the configured credentials of a shared client raise when the SDK asks for them while the client carries,
    or is being given, another identity (:meth:`ClientState.declines_configured`): the SDK then signs nothing in.

    The ORM's public ``SurrealDbConnectionError``, retryable, ``may_have_run=False``: over HTTP, it is what the request
    that needed the credentials raises, nothing sent, whether the ORM or the application made it. Marked
    (:func:`is_declined`) so that it is never announced to the connection's listeners.
    """
    error = SurrealDbConnectionError(_DECLINED)
    error.retryable = True
    error.may_have_run = False
    error._orm_declined = True  # type: ignore[attr-defined]
    return error


def is_declined(exc: BaseException) -> bool:
    """Whether *exc* is the configured credentials declining (:func:`configured_signin_declined`)."""
    return getattr(exc, "_orm_declined", False) is True


#: What an identity call claims when the identity it sets is not known before the server answers (a sign-in).
_ANY_IDENTITY = object()


class Undecided(enum.Enum):
    """What the guard's owner answers when the post-reconnect check reached no decision (:class:`GuardOwner`)."""

    #: The manager stamped the client while the check ran: the check starts over for the same reconnect.
    START_OVER = "start over"
    #: The connection failed again during the check: the check of the next reconnect decides.
    NO_DECISION = "no decision"


class GuardOwner(Protocol):
    """What the post-reconnect check of a guarded client asks of its owner, the connection manager (v0.51.0)."""

    def _guard_superseded(self, client: Any, state: "_Guard") -> bool:
        """Whether *client* is no longer what the connection serves (older settings, another stored session)."""
        ...  # pragma: no cover

    async def _guard_replace(self, client: Any) -> None:
        """Stop serving *client*: the next call of the connection gets a new client."""
        ...  # pragma: no cover

    async def _guard_lost(
        self, client: Any, state: ClientState, start: IdentityStamp | None
    ) -> BaseException | Undecided | None:
        """*client*'s identity was not the one the manager put on it (after a reconnect, or noted outside one; over
        HTTP, the configured identity's token held instead of a session): put it back (``None``), or the error every
        request of the reconnect raises, or :class:`Undecided`."""
        ...  # pragma: no cover

    def _guard_confirmed(self, client: Any) -> None:
        """*client*'s identity was confirmed after a reconnect."""
        ...  # pragma: no cover

    def _guard_event(self, event: str, args: tuple[Any, ...]) -> None:
        """Announce the client's *event* to the connection's ``on()`` listeners, with *args*."""
        ...  # pragma: no cover

    async def _http_refused(self, client: Any, state: ClientState, refused: SurrealDbConnectionError) -> Any:
        """The server refused a request of the shared HTTP *client* with 401 (*refused*, the error raised for it):
        the client to make it on once more, or ``None`` to raise *refused*."""
        ...  # pragma: no cover


def _copy_error(error: BaseException) -> BaseException:
    """A copy of *error* to raise in one more task: the same class, message, attributes and cause, no traceback."""
    copied = copy.copy(error)
    copied.__cause__ = error.__cause__
    return copied.with_traceback(None)


class _Guard(ClientState):
    """The per-client state of a shared WebSocket client (:func:`guard`).

    Holds a weak reference to its client and to its owner, so the client's listeners and its ``connect()``
    replacement never keep either alive; of an identity, it keeps hashes and the configured user's name only.
    """

    def __init__(self, client: Any, *, sdk_reconnect: bool, epoch: int, dropped: str, owner: GuardOwner | None) -> None:
        super().__init__(epoch=epoch, owner=owner)
        self._client = weakref.ref(client)
        self.sdk_reconnect = sdk_reconnect
        self.dropped = dropped
        #: How many times the client's reader stopped (a drop or a close).
        self.drops = 0
        #: The reconnect generation: how many reconnects the SDK started.
        self.generation = 0
        #: How many identities the SDK noted on the client's own session, outside a reconnect, that the manager did not
        #: put on the client (:meth:`on_auth`): each one makes the server confirm the identity before the next request.
        self.noted = 0
        #: Those identities, in order (hashed identity keys; ``None`` for a sign-out).
        self._noted_keys: list[str | None] = []
        #: The last generation, and the last count of :attr:`noted`, whose check decided.
        self.checked = 0
        self.checked_noted = 0
        #: What every request of that generation raises, or ``None`` when its check passed.
        self.failure: BaseException | None = None
        #: The identities the SDK noted on the client's own session during the current generation (hashed identity
        #: keys; ``None`` for a sign-out), whichever task noted them.
        self.seen: list[str | None] = []
        #: The last check started, and the generation and count of :attr:`noted` it decides.
        self.check_task: asyncio.Task[None] | None = None
        self._check_round: tuple[int, int] = (-1, -1)
        #: The checks still running: their own requests go through without waiting for a check.
        self._check_tasks: set[asyncio.Task[None]] = set()
        #: Whether the SDK started a reconnect it has not finished.
        self.reconnecting = False
        #: Internal observers of the client's status events, called with the event's name once the guard handled it.
        self.observers: list[Callable[[str], None]] = []

    def _notify(self, event: str) -> None:
        for observer in list(self.observers):
            with contextlib.suppress(Exception):
                observer(event)

    def _forwards(self) -> bool:
        """Whether the client's events reach its connection's ``on()`` listeners now: never from a client that
        refuses its requests (retired by the ORM, or refused after a drop), nor without an owner."""
        client = self._client()
        return self._owner is not None and client is not None and not is_retired(client)

    def _forward(self, event: str, *args: Any) -> None:
        """Announce *event* to the owner connection's ``on()`` listeners (which log and ignore what they raise)."""
        owner = None if self._owner is None else self._owner()
        if owner is not None:
            owner._guard_event(event, args)

    def on_connecting(self) -> None:
        """The SDK's ``connecting`` event: it opens a socket."""
        if self._forwards():
            self._forward("connecting")

    def on_reconnecting(self) -> None:
        """The SDK's ``reconnecting`` event: the reader stopped and the SDK replays the session."""
        forwards = self._forwards()
        self.drops += 1
        self.generation += 1
        self.seen = []
        self.reconnecting = True
        if forwards:
            self._forward("reconnecting")
        self._notify("reconnecting")

    def on_connected(self, *version: Any) -> None:
        """The SDK's ``connected`` event (not a signal of anything: the SDK sends it again for one connection)."""
        forwards = self._forwards()
        self.reconnecting = False
        if forwards:
            self._forward("connected", *version)
        self._notify("connected")

    def on_disconnected(self) -> None:
        """The SDK's ``disconnected`` event: the reader stopped and nothing replays the connection (the SDK's
        reconnect is off, or it gave up), or the client was closed.

        Announced to the listeners when the client did not refuse its requests before this event: the refusal the
        event itself installs ends what the listeners hear of the client (the give-up's own ``"error"``, which the SDK
        sends next, and its renewal timer's failures)."""
        forwards = self._forwards()
        self.drops += 1
        client = self._client()
        if client is not None:
            # The client refuses every request from now on, before any of them can be sent on a connection the ORM
            # did not set up. A deliberate retirement keeps its reason.
            refuse(client, self.dropped, retryable=True)
        self.reconnecting = False
        if forwards:
            self._forward("disconnected")
        self._notify("disconnected")

    def on_error(self, exc: BaseException) -> None:
        """The SDK's ``error`` event (a failed reconnect attempt or renewal): announced as an ORM error
        (:func:`event_error`). A sign-in the configured credentials declined (:meth:`declines_configured`) is not an
        error of the connection: it is not announced."""
        if is_declined(exc):
            return
        if self._forwards():
            self._forward("error", event_error(exc))

    def on_auth(self, tokens: Any, session_id: Any = None) -> None:
        """The SDK's ``auth`` event: an identity it noted on a session. Recorded for the client's own session only.

        During a reconnect, the post-reconnect check decides what it means. Outside one, an identity the manager did
        not put on the client — noted while the client carries a session, or while an identity call is in progress on
        it, and not what that call sets — makes the server confirm the client's identity before the next request
        (:attr:`noted`), whichever task noted it. The configured identity noted while the client carries it is the
        SDK keeping it up to date: nothing to confirm.
        """
        if session_id is not None:
            return
        access = None if tokens is None else getattr(tokens, "access", None)
        key = None if access is None else key_hash(identity_key(access))
        self.seen.append(key)
        if self.reconnecting:
            return
        if self._claims:
            if any(claim is _ANY_IDENTITY or claim == key for claim in self._claims):
                return
        elif self.kind not in ("stored", "unstored") or key == self.expected:
            return
        self._noted_keys.append(key)
        self.noted += 1

    def declines_configured(self) -> bool:
        """Whether the configured credentials refuse to sign the client in now: while it is connected and carries a
        session, or an identity call is in progress on it. Only the SDK asks for them, and only the configured
        identity is theirs to put on the client; a reconnect, which the post-reconnect check follows, is never
        declined."""
        client = self._client()
        if client is None or self.reconnecting or getattr(client, "status", None) != "connected":
            return False
        return bool(self._claims) or self.kind in ("stored", "unstored")

    def due(self) -> bool:
        """Whether a check must decide before the next request: a reconnect, or an identity the SDK noted outside one
        (:attr:`noted`), not decided yet."""
        return (self.checked, self.checked_noted) != (self.generation, self.noted)

    def dropped_error(self) -> SurrealDbConnectionError:
        """The retryable error of a request the client will not let through after a drop: nothing was sent."""
        error = SurrealDbConnectionError(self.dropped)
        error.retryable = True
        error.may_have_run = False
        return error

    def is_check(self) -> bool:
        """Whether the running task is one of this client's post-reconnect checks."""
        task = asyncio.current_task()
        return task is not None and task in self._check_tasks

    async def check(self) -> None:
        """Wait for the check of the current generation and count of noted identities, starting it when none runs.

        The check runs in a task of its own, shielded: a request that is cancelled while it waits never cancels it.
        """
        decides = (self.generation, self.noted)
        task = self.check_task
        if task is None or task.done() or self._check_round != decides:
            task = asyncio.get_running_loop().create_task(self._check(*decides))
            self._check_tasks.add(task)
            task.add_done_callback(self._check_tasks.discard)
            self.check_task, self._check_round = task, decides
        await asyncio.shield(task)

    def _decide(self, generation: int, noted: int, failure: BaseException | None) -> None:
        if (generation, noted) > (self.checked, self.checked_noted):
            self.checked, self.checked_noted, self.failure = generation, noted, failure

    def _confirms(self, answer: Any) -> bool:
        """Whether *answer*, the server's claims for the client's own session, are the identity expected."""
        if not isinstance(answer, dict):
            return False
        expected = self.expected
        if isinstance(expected, tuple):
            return _is_configured(answer, expected[1])
        return expected is not None and key_hash(identity_key(answer)) == expected

    async def _check(self, generation: int, noted: int) -> None:
        """The identity check: decide once, for the reconnect *generation* and the first *noted* identities the SDK
        noted outside a reconnect, whether the client still runs as the identity the manager put on it.

        In order: a client the connection no longer serves is replaced; an identity the SDK noted — during the
        reconnect when the check follows one, else outside it (:attr:`noted`) — that is not the stamp's is a loss;
        otherwise the server must confirm the identity (:data:`_CONFIRM_IDENTITY`), anything else being a loss. A loss
        is handled by the owner, by what the manager put on the client. A stamp made while the check runs makes it
        start over; a connection failure ends it without a decision.
        """
        client = self._client()
        owner = None if self._owner is None else self._owner()
        if client is None:  # pragma: no cover - the waiting request holds the client
            return
        after_reconnect = generation != self.checked
        while True:
            start = self.stamp
            if owner is not None and owner._guard_superseded(client, self):
                await owner._guard_replace(client)
                self._decide(generation, noted, self.dropped_error())
                return
            # An identity the SDK noted that the manager did not put on the client: compared with the stamp as it is
            # now, so the manager's own identity call, stamped in the same step, is never taken for a foreign one.
            # The configured identity is signed in afresh at every reconnect: the server confirms it below.
            keys = (self.seen if after_reconnect else []) + self._noted_keys[self.checked_noted : noted]
            lost = self.kind in ("stored", "unstored") and any(key != self.expected for key in keys)
            if not lost:
                try:
                    answer = await query(client, _CONFIRM_IDENTITY)
                except SurrealDbConnectionError:
                    return  # the connection failed again: the next reconnect's check decides
                except Exception:
                    lost = True  # the server did not confirm the identity
                else:
                    if self.stamp != start:
                        continue
                    lost = not self._confirms(answer)
            if self.stamp != start:
                continue
            if not lost:
                if owner is not None:
                    owner._guard_confirmed(client)
                self._decide(generation, noted, None)
                return
            if owner is None:
                refuse(client, self.dropped, retryable=True)
                self._decide(generation, noted, self.dropped_error())
                return
            outcome = await owner._guard_lost(client, self, start)
            if outcome is Undecided.START_OVER:
                continue
            if outcome is Undecided.NO_DECISION:
                return
            self._decide(generation, noted, outcome)
            return

    async def raise_decided(self, client: Any, url: str | None) -> None:
        """Raise what a request on *client* must raise instead of being let through: the outcome of the current
        check when it failed, else the refusal of a client that refuses its requests."""
        if not self.due() and self.failure is not None:
            raise _copy_error(self.failure)
        if is_retired(client):
            await client.connect(url)  # the refusal: raises, nothing is sent


def guard(client: Any, *, sdk_reconnect: bool, epoch: int, dropped: str, owner: GuardOwner | None = None) -> _Guard | None:
    """Install the connection manager's guard on the shared WebSocket *client* (v0.51.0), before its ``connect()``.

    The guard follows the client's connection through the SDK's events. When nothing will replay the connection (the
    SDK's reconnect is off, or it gave up, or the client was closed), the client refuses every request from then on
    (:func:`refuse`, retryable, *dropped*), at once, in the SDK's own event. Its ``connect()``, which every request of
    the SDK goes through, is replaced on the instance:

    - a request that was inside ``connect()`` when the reader stopped is not let through as it is: it waits for the
      SDK's reconnect, or raises the refusal, so nothing is sent on a connection the ORM did not set up;
    - after a reconnect, no request is let through before the post-reconnect check decided, once for the reconnect,
      that the client still runs as the identity the manager put on it (the server must confirm it); a request of a
      reconnect whose check failed raises the check's outcome;
    - a request let through is marked as handed to the transport (``may_have_run``, :func:`_sdk_call`).

    The client's status events and errors are announced to the *owner* connection's ``on()`` listeners
    (``GuardOwner._guard_event``) until the client refuses its requests; its SDK ``"auth"`` and ``"using"`` events
    never are (the connection announces the changes of its stored session itself).

    A no-op for an object that is not an SDK WebSocket client (fakes, HTTP, the embedded engine), like
    :func:`refuse`.

    :param sdk_reconnect: whether the client was built with the SDK's reconnect on.
    :param epoch: the connection's settings epoch the client is built under.
    :param dropped: the text of the refusal of a dropped client.
    :param owner: the connection manager the post-reconnect check asks (:class:`GuardOwner`); without one, a loss
        makes the client refuse its requests.
    :return: the guard, or ``None`` when none was installed.
    """
    if SdkAsyncWsConnection is None or not isinstance(client, SdkAsyncWsConnection):
        return None
    state = _Guard(client, sdk_reconnect=sdk_reconnect, epoch=epoch, dropped=dropped, owner=owner)
    client._orm_guard = state  # type: ignore[attr-defined]
    client.subscribe("connecting", state.on_connecting)
    client.subscribe("reconnecting", state.on_reconnecting)
    client.subscribe("connected", state.on_connected)
    client.subscribe("disconnected", state.on_disconnected)
    client.subscribe("error", state.on_error)
    client.subscribe("auth", state.on_auth)
    # The class's connect, called with the client: a bound method kept here would keep the client alive.
    original = type(client).connect
    held = state._client

    async def gated(url: str | None = None) -> None:
        target = held()
        if target is None:  # pragma: no cover - the caller holds the client
            return
        if state.is_check():
            await original(target, url)
            _reached_transport.set(True)
            return
        while True:
            seen = state.drops
            try:
                await original(target, url)  # waits while the SDK reconnects
            except ConnectionUnavailableError:
                # The SDK gave up while the request waited: the client's refusal says so (nothing was sent).
                if state.drops != seen and is_retired(target):
                    await state.raise_decided(target, url)
                raise
            if state.drops != seen:
                # The reader stopped while the request was inside connect(): it waits for the replay, then for the
                # check, or raises the refusal.
                if is_retired(target):
                    await target.connect(url)
                continue
            if state.due():
                await state.check()
                if state.drops != seen or state.due():
                    # The connection dropped again during the check, or it decided nothing: go round again.
                    if is_retired(target):
                        await state.raise_decided(target, url)
                    continue
            await state.raise_decided(target, url)
            break
        _reached_transport.set(True)

    client.connect = gated  # type: ignore[method-assign]
    _claim_identity_calls(client, state, held)
    return state


def _claim_identity_calls(client: Any, state: ClientState, held: "weakref.ref[Any]") -> None:
    """Replace the identity calls of the shared *client* (*held* weakly) on the instance, so that each one, on the
    client's own session, claims the identity it sets while it runs (:meth:`ClientState.claim`): the manager's and the
    application's alike. The class's method is looked up at each call."""

    def claiming(name: str, session_at: int, identity: Callable[[tuple[Any, ...], dict[str, Any]], object]) -> None:
        async def call(*args: Any, **kwargs: Any) -> Any:
            target = held()
            if target is None:  # pragma: no cover - the caller holds the client
                raise SurrealDbConnectionError("The client is gone.")
            method = getattr(type(target), name)
            session = args[session_at] if len(args) > session_at else kwargs.get("session_id")
            if session is not None:
                return await method(target, *args, **kwargs)
            with state.claim(identity(args, kwargs)):
                return await method(target, *args, **kwargs)

        setattr(client, name, call)

    def token_identity(args: tuple[Any, ...], kwargs: dict[str, Any]) -> object:
        token = args[0] if args else kwargs.get("token")
        return key_hash(identity_key(token)) if isinstance(token, str) else _ANY_IDENTITY

    claiming("authenticate", 1, token_identity)
    claiming("invalidate", 0, lambda args, kwargs: None)
    claiming("signin", 1, lambda args, kwargs: _ANY_IDENTITY)
    claiming("signup", 1, lambda args, kwargs: _ANY_IDENTITY)


def status_of(client: Any) -> ConnectionStatus:
    """Where the cached *client* is (``get_status()``): ``"disconnected"`` once it refuses its requests, a WebSocket
    client's SDK status, else ``"connected"`` (an HTTP client holds no connection between its requests, the embedded
    engine runs in the process)."""
    if is_retired(client):
        return "disconnected"
    if SdkAsyncWsConnection is not None and isinstance(client, SdkAsyncWsConnection):
        status: ConnectionStatus = client.status
        return status
    return "connected"


def replays(client: Any) -> bool:
    """Whether *client* is a shared WebSocket client whose connection the SDK reconnects behind the guard: such a
    client is replaced only when it refuses its requests."""
    state = state_of(client)
    return isinstance(state, _Guard) and state.sdk_reconnect


def state_of(client: Any) -> ClientState | None:
    """The :class:`ClientState` the connection manager keeps on *client*, or ``None``."""
    attributes = getattr(client, "__dict__", {})
    found = attributes.get("_orm_guard") or attributes.get("_orm_state")
    return found if isinstance(found, ClientState) else None


def track(
    client: Any, *, epoch: int, owner: GuardOwner | None = None, renew_access: bool = False, user: str | None = None
) -> ClientState | None:
    """Give the shared HTTP *client* its :class:`ClientState` (v0.51.0); a no-op for any other object.

    :param owner: the connection manager, asked what to do with a request the server refused with 401, and with a
        request made while the client holds the configured identity instead of its session (:func:`_held_identity`).
    :param renew_access: the connection's setting: without it, such a request is never made again.
    :param user: the configured user's name.
    """
    if SdkAsyncHttpConnection is None or not isinstance(client, SdkAsyncHttpConnection):
        return None
    state = ClientState(epoch=epoch, owner=owner, renew_access=renew_access, user=user)
    client._orm_state = state  # type: ignore[attr-defined]
    _claim_identity_calls(client, state, weakref.ref(client))
    return state


def note_identity(client: Any, stamp: IdentityStamp, expected: str | tuple[str, str | None]) -> None:
    """Record on *client*'s state the identity the connection manager just put on it, in the same synchronous step
    as the identity call. A no-op for a client without a state."""
    state = state_of(client)
    if state is not None:
        state.kind, state.stamp, state.expected = stamp.kind, stamp, expected


#: How often :func:`wait_idle` looks at a client's in-flight count, in seconds.
_IDLE_POLL = 0.02


async def wait_idle(client: Any, timeout: float, *, caller: asyncio.Task[Any] | None = None) -> None:
    """Wait until no frontier call is in progress on *client* (:func:`in_flight`) and every interactive transaction
    open on it ended (:func:`open_transactions`), but those *caller* opened, at most *timeout* seconds."""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(timeout):
            while in_flight(client) or open_transactions(client, excluding=caller):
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
