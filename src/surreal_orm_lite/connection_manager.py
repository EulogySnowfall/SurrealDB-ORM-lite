import asyncio
import concurrent.futures
import contextlib
import dataclasses
import enum
import functools
import hashlib
import inspect
import logging
import re
import secrets
import threading
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from functools import lru_cache
from typing import Any, ClassVar, Concatenate, Final, Literal, ParamSpec, TypeVar, cast
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from . import _client
from . import cache as _cache
from . import decoding as _decoding
from . import encoding as _encoding
from ._sdk import (
    AsyncSurreal,
    Features,
    NotFoundError,
    ServerError,
    TransportError,
    UnexpectedResponseError,
    UnsupportedEngineError,
    UnsupportedFeatureError,
    UnsupportedVersionError,
)
from .auth import AuthTokens, build_auth_payload, wrap_auth_error
from .connection_config import ConnectionConfig
from .embedded import (
    ENGINE_MISSING,
    ephemeral_unsupported,
    is_embedded_url,
    is_memory_url,
    require_supported_url,
    store_key,
)
from .exceptions import (
    SurrealDbAuthenticationError,
    SurrealDbConflictError,
    SurrealDbConnectionError,
    SurrealDbError,
    SurrealDbNotFoundError,
    SurrealDbValidationError,
)
from .functions import build_call_statement, normalize_function_name, parse_function_parameters
from .live import (
    LiveIterator,
    cancellation_lost,
    close_all_subscribers,
    is_connection_failure,
    is_dead,
    mark_killed,
    open_stream,
    owner_of,
    recv_task_of,
    release_subscribers,
    require_websocket,
)
from .resilience import (
    CONNECTION_EVENTS,
    ConnectionEvent,
    ConnectionStatus,
    IdentityStamp,
    ReconnectPolicy,
    StampKind,
    call_listeners,
    identity_key,
    key_hash,
)
from .routing import check_call_transaction, check_name
from .schema import (
    Event,
    ensure_async_events_supported,
    event_subject,
    function_ddl,
    remove_event_statement,
    remove_function_statement,
)
from .search import (
    Analyzer,
    apply_analyzer,
    apply_analyzer_removal,
    checked_analyzer,
    checked_overwrite,
    remove_analyzer_statement,
)
from .transaction import BufferedTransaction, InteractiveTransaction, Transaction
from .utils import apply_ddl_statements

logger = logging.getLogger(__name__)

# Strong references to fire-and-forget closes, which the event loop alone would let be collected.
_BACKGROUND: set[asyncio.Task[Any]] = set()

# How long a KILL that failed on a transport error waits for the SDK's receive loop to end, before
# deciding the connection is still up (and the failure a real one).
_DROP_SETTLE_TIMEOUT = 1.0


@lru_cache(maxsize=256)
def _cached_type_adapter(return_type: Any) -> TypeAdapter[Any]:
    """Build (once) the ``TypeAdapter`` for *return_type*."""
    return TypeAdapter(return_type)


def _type_adapter(return_type: Any) -> TypeAdapter[Any]:
    """Return the ``TypeAdapter`` for *return_type*, cached when the type is hashable.

    Building an adapter compiles a validator, which is far more expensive than the call it
    guards; every realistic ``return_type`` (a model, a dataclass, ``list[Model]``, ``int``)
    is hashable and hits the cache. Unhashable annotations still work, uncached.
    """
    try:
        return _cached_type_adapter(return_type)
    except TypeError:
        return TypeAdapter(return_type)


#: How many times this process has dropped cached stored-function signatures (v0.31.0). Bumped by
#: ``SurrealDBConnectionManager._forget_function_signature()`` and ``clear_function_signature_cache()`` in the same
#: synchronous step as what they drop; ``_function_signature()`` notes it before each ``INFO FOR DB`` and stores the
#: answer only if it has not moved since. One counter for the whole process, outside ``_STATE``: dropping more than
#: needed only costs one more read.
_signature_epoch = 0


def _bump_signature_epoch() -> None:
    """Record that cached stored-function signatures were dropped: a read in flight is no longer stored."""
    global _signature_epoch
    _signature_epoch += 1


class _Any(enum.Enum):
    """The type of :data:`_ANY`."""

    ANY = enum.auto()


#: ``_set_stored(…, expected=_ANY)``: replace the stored session whatever it is.
_ANY: Final = _Any.ANY

#: The text of the error waiters of a renewal of the stored session get when the renewal was interrupted.
_RENEWAL_INTERRUPTED = "The renewal of the stored session was interrupted; the stored session is kept."
#: What a renewal waiting on a revocation of the stored refresh token raises once it is revoked.
_REVOKED_TEXT = "The stored refresh token was revoked; there is none left to renew the session with."
#: What a renewal raises when another identity's session was stored instead of the one it renews.
_RENEWAL_SUPERSEDED_TEXT = "The stored session was not renewed: another session was stored meanwhile (signin or authenticate)."


async def _read_function_signature(client: Any, function: str) -> tuple[str, ...]:
    """Read the declared parameter names of *function* (``"fn::…"``), in order, from ``INFO FOR DB`` on *client*.

    :raises SurrealDbError: the read failed.
    :raises SurrealDbNotFoundError: the database has no such function.
    """
    try:
        info = await _client.query(client, "INFO FOR DB;", {})
    except Exception as exc:
        raise SurrealDbError(f"Could not read the signature of {function!r}: {exc}") from exc

    functions = info.get("functions", {}) if isinstance(info, dict) else {}
    # INFO FOR DB keys functions WITHOUT the fn:: prefix.
    define = functions.get(function[len("fn::") :])
    if not define:
        raise SurrealDbNotFoundError(f"Stored function {function!r} does not exist.")
    return parse_function_parameters(str(define))


@dataclasses.dataclass(frozen=True)
class _ManagerState:
    """The connection state ``embedded_database()`` puts back after its block. Secrets stay out of the repr.

    Taken and restored by :meth:`SurrealDBConnectionManager._enter_embedded_block` and
    :meth:`SurrealDBConnectionManager._exit_embedded_block`: the settings, the stored session, the event loops in
    the lost-identity state and the embedded slot (an outer engine is detached for the block, not closed). v0.51.0
    adds the connection's reconnect policy and renewal setting.
    """

    url: str | None
    user: str | None
    password: str | None = dataclasses.field(repr=False)
    namespace: str | None
    database: str | None
    session_token: str | None = dataclasses.field(repr=False)
    refresh_token: str | None = dataclasses.field(repr=False)
    lost_identity: tuple[asyncio.AbstractEventLoop, ...]
    embedded_client: Any
    embedded_url: str | None
    embedded_selection: tuple[str | None, str | None] | None
    embedded_owner: bool = True
    embedded_owner_user: bool = False
    embedded_owner_secret: str | None = dataclasses.field(default=None, repr=False)
    embedded_closed: bool = False
    reconnect: bool | ReconnectPolicy = True
    renew_access: bool = True


#: A connection's state (v0.29.0): each name-mangled state attribute of :class:`SurrealDBConnectionManager`, with
#: the factory of its fresh value. A connection class gets one fresh value of each (:func:`_new_connection_class`);
#: a state attribute declared without an entry here would be shared by every connection, which a test forbids.
_STATE: Final[tuple[tuple[str, Callable[[], Any]], ...]] = (
    ("url", lambda: None),
    ("user", lambda: None),
    ("password", lambda: None),
    ("namespace", lambda: None),
    ("database", lambda: None),
    ("clients", weakref.WeakKeyDictionary),
    ("open_locks", weakref.WeakKeyDictionary),
    ("function_signatures", dict),
    ("session_token", lambda: None),
    ("refresh_token", lambda: None),
    ("client_identities", weakref.WeakKeyDictionary),
    ("lost_identity", weakref.WeakSet),
    ("embedded_client", lambda: None),
    ("embedded_url", lambda: None),
    ("embedded_selection", lambda: None),
    ("embedded_owner", lambda: True),
    ("embedded_owner_user", lambda: False),
    ("embedded_owner_secret", lambda: None),
    ("embedded_lock", threading.Lock),
    ("generation", lambda: 0),
    # Connection resilience (v0.51.0)
    ("reconnect", lambda: True),
    ("renew_access", lambda: True),
    ("listeners", dict),
    ("listener_lock", threading.Lock),
    ("settings_epoch", lambda: 0),
    ("session_lock", threading.Lock),
    ("renewing", lambda: None),
)

#: Which connection a routed classmethod acts on when called on the router: the current one (the
#: explicit name, else the ``using()`` override, else ``"default"``), always the default one, every registered one,
#: or the one whose live stream started the uuid.
_Policy = Literal["current", "default", "every", "live"]

#: What :meth:`SurrealDBConnectionManager._route` does with a connection name that is not registered: raise
#: ``ValueError``, or answer ``None`` so the routed method returns ``None`` without running (``close_connection`` only).
_UnknownName = Literal["raise", "ignore"]

_P = ParamSpec("_P")
_R = TypeVar("_R")
_M = TypeVar("_M", bound="SurrealDBConnectionManager")


def _routed(
    policy: _Policy,
    *,
    unknown_name: _UnknownName = "raise",
) -> Callable[[Callable[Concatenate[type[_M], _P], _R]], Callable[Concatenate[type[_M], _P], _R]]:
    """Run a classmethod of :class:`SurrealDBConnectionManager` on the connection class it resolves to.

    Called on the router, the method runs on the connection class :meth:`SurrealDBConnectionManager._route`
    returns; called on a connection class, on that class itself, so a method body never re-routes its internal
    calls. Two wrappers, chosen once here: an ``async def`` one for a coroutine function, so
    ``inspect.iscoroutinefunction()`` keeps its answer (Python 3.11 has no ``inspect.markcoroutinefunction()``),
    and a plain one for the rest — the ``asynccontextmanager`` factories included, which resolve at the call. The
    explicit connection name is read only from a ``name`` parameter declared first after ``cls``. With the
    ``"live"`` policy, the router first asks :func:`~surreal_orm_lite.live.owner_of` which connection's stream
    registered the ``query_uuid`` (the first parameter after ``cls``) on this loop, and runs there while that name
    is registered; otherwise, the current connection. The wrapper carries ``functools.wraps`` and the marker
    ``__surreal_routed__`` (the policy). Under ``@classmethod``, and above ``@contextlib.asynccontextmanager``;
    under ``@_cache.invalidates(...)`` too (``signup``), whose wrapper stays outermost.

    A method that takes ``name`` (``get_client``, ``close_connection``, ``transaction``) keeps it in code and for
    type checkers, but its wrapper's ``__signature__`` leaves it out: ``inspect.signature()`` shows what
    it showed in v0.28.0, so a framework that fills parameters from a request (FastAPI's
    ``Depends(SurrealDBConnectionManager.get_client)``) never lets request data choose the connection.
    ``inspect.unwrap()`` still reaches the declared ``name``.

    With ``unknown_name="ignore"`` (``close_connection`` alone), a connection name that is not registered — given
    explicitly, or the active ``using()`` name removed meanwhile — makes the coroutine return ``None`` without
    running the method.
    """

    def decorate(func: Callable[Concatenate[type[_M], _P], _R]) -> Callable[Concatenate[type[_M], _P], _R]:
        signature = inspect.signature(func)
        parameters = list(signature.parameters)
        takes_name = len(parameters) > 1 and parameters[1] == "name"
        takes_uuid = policy == "live" and len(parameters) > 1 and parameters[1] == "query_uuid"

        def explicit_name(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
            if not takes_name:
                return None
            return args[0] if args else kwargs.get("name")

        def target_of(cls: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
            if takes_uuid and cls._connection_name is None:
                # On the router: the connection whose live stream registered the uuid on this loop, while that
                # name is registered — a uuid belongs to the client that started it, not to the current one.
                query_uuid = args[0] if args else kwargs.get("query_uuid")
                owner = None if query_uuid is None else owner_of(query_uuid)
                connection = None if owner is None else _REGISTRY.get(owner)
                if connection is not None:
                    return connection
            return cls._route(explicit_name(args, kwargs), policy=policy, unknown_name=unknown_name)

        body: Any = func
        wrapper: Any
        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def routed_coroutine(cls: Any, *args: Any, **kwargs: Any) -> Any:
                if policy == "every" and cls._connection_name is None:
                    # On the router: every registered connection, then whatever live reader none of them owns.
                    for connection in list(_REGISTRY.values()):
                        await body(connection, *args, **kwargs)
                    close_all_subscribers(every_loop=True)
                    return None
                target = target_of(cls, args, kwargs)
                if target is None:
                    return None  # unknown_name="ignore": a name that is not registered
                return await body(target, *args, **kwargs)

            wrapper = routed_coroutine
        else:

            @functools.wraps(func)
            def routed(cls: Any, *args: Any, **kwargs: Any) -> Any:
                target = target_of(cls, args, kwargs)
                return body(target, *args, **kwargs)

            wrapper = routed
        wrapper.__surreal_routed__ = policy
        if takes_name:
            # Hidden from introspection only: ``cls`` stays, without it ``inspect.signature()`` of the
            # bound method raises; later parameters and the return annotation stay too.
            wrapper.__signature__ = signature.replace(
                parameters=[parameter for index, parameter in enumerate(signature.parameters.values()) if index != 1]
            )
        return cast(Callable[Concatenate[type[_M], _P], _R], wrapper)

    return decorate


class SurrealDBConnectionManager:
    """The connection manager: settings, per-event-loop clients, the session, transactions and live queries.

    Every classmethod acts on a **connection**. Each connection — the default one included — is a private subclass
    of this class whose name-mangled class attributes are that connection's state (:data:`_STATE`), so every method
    body runs unchanged on its connection's class. This class itself holds no connection state: a classmethod called
    on it resolves the connection class — the ``name`` it is given, else the innermost :meth:`using` block's, else
    the default one — and runs there.
    """

    #: The connection's name on a connection class; ``None`` on this class, the router.
    _connection_name: ClassVar[str | None] = None

    # The template of a connection's state: every name-mangled attribute below has an entry in _STATE, and a
    # connection class gets fresh values of its own. Never written on the router itself.
    __url: str | None = None
    __user: str | None = None
    __password: str | None = None
    __namespace: str | None = None
    __database: str | None = None

    # One client per event loop, never one client shared between loops. A WebSocket client
    # is bound to the loop it connected on, and handing it to another loop fails with
    # "got Future attached to a different loop" — or, worse, hangs (issue #163). Two
    # successive asyncio.run() calls were enough to hit it. A WeakKeyDictionary means a loop
    # that is garbage-collected takes its entry with it; loops that are merely closed are
    # pruned on the next get_client().
    __clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any]" = weakref.WeakKeyDictionary()

    # One lock per event loop around opening a client. Without it, N callers that find the cache
    # empty at once — at start-up, or every live stream resubscribing after the same drop — each
    # open a connection and the last one wins the cache; the others leak their socket, and a live
    # query started on one of them can never be killed. A lock belongs to its loop, hence per loop.
    __open_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()

    # Declared parameter names of stored functions, keyed by (url, namespace, database, fn
    # name). SurrealQL function arguments are positional, so `params=` needs the declaration
    # order; reading it costs one INFO FOR DB, which is worth caching. The url is part of the
    # key because set_url() repoints the manager at another server without clearing the cache:
    # without it, a signature read from one server would silently order `params=` for another.
    __function_signatures: dict[tuple[str | None, str | None, str | None, str], tuple[str, ...]] = {}

    # The identity the manager re-establishes on every new connection. Clients are per event
    # loop and are dropped whenever a loop dies, so without replaying the token a reconnect
    # would silently hand the caller back the configured root identity — a privilege change
    # nobody asked for. The refresh token rides along so an application can renew without
    # keeping the password.
    __session_token: str | None = None
    __refresh_token: str | None = None

    # Identity bookkeeping (v0.21.0). A dropped WebSocket is now replaced by a new connection,
    # which comes back as the identity the manager *replays*: the stored session token, else the
    # configured user. That is only sound when it is the identity the dead connection had.
    #
    # * The replay identity is a fingerprint of what a new connection is built from — url,
    #   namespace, database, user and stored token — computed live, so a change that restores
    #   the same values (an idempotent set_connection(), signin then invalidate()) is no change.
    # * Each client carries a stamp ``(fingerprint, replayable)``, set whenever the manager sets
    #   its identity: opened (and replayed), signed in, authenticated, invalidated.
    #   ``replayable`` is False after ``store=False``: the client runs as someone a reconnect
    #   will not restore. Since v0.51.0 the stamp is an ``IdentityStamp``, which also records
    #   what the manager put on the client (``kind``) and a serial new at every stamp; the
    #   fingerprint hashes the stored token's identity key (its claims, not the token), so a
    #   renewed token of the same user is the same identity.
    #
    # A live stream resubscribes only if its client's stamp was replayable and still matches the
    # replay identity. And when a client whose stamp is *not* replayable dies, its loop enters a
    # "lost identity" state in which get_client() raises until the application re-establishes an
    # identity — rather than silently answering as the configured (root) user. Per client and per
    # loop rather than global: clients are per event loop (issue #163).
    __client_identities: "weakref.WeakKeyDictionary[Any, IdentityStamp]" = weakref.WeakKeyDictionary()
    __lost_identity: "weakref.WeakSet[asyncio.AbstractEventLoop]" = weakref.WeakSet()

    # The SDK's in-process engine (v0.25.0): ONE client for the whole process, in this slot beside
    # the per-loop cache. Measured with SDK 2.0.0: an embedded client is not bound to a
    # loop — one client serves every loop and thread — while each new client on ``mem://`` is a new,
    # empty database, and two clients on one ``surrealkv://`` path are two engines that miss each
    # other's writes. The per-loop rule of issue #163 would give every loop and thread a database of
    # its own. The lock serialises opening and resetting across loops and threads; it is taken
    # cooperatively (_embedded_guard), never by blocking a loop.
    #
    # A namespace/database change is a new *selection* on that one engine, and it resets the shared
    # session — back to the in-process owner (below), then use() — instead of replaying the
    # stored token: a record session cannot write in another database and reads
    # nothing there, and replaying a token moves the session back to the database it was issued for,
    # silently undoing the selection. ``__embedded_selection`` is ``None`` while a client is in the
    # slot when the selection is *stale* (a reset failed, or is under way): the next get_client()
    # resets again before handing the client out.
    __embedded_client: Any = None
    __embedded_url: str | None = None
    __embedded_selection: tuple[str | None, str | None] | None = None
    __embedded_lock: threading.Lock = threading.Lock()

    # The owner session (v0.50.0, spec §5.7, D17). The engine's session starts as the in-process owner, and with SDK 3.0
    # (SurrealDB core 4.0) invalidate() leaves it anonymous and denied — no way back by itself. So the slot tracks
    # whether the shared session is still the owner: True at open, False once an identity exchange *succeeded* on it
    # (a failed one leaves the session unchanged). Back to the owner, a file-backed engine is closed and connected
    # again (its data kept); an in-memory one signs in as a temporary owner user the slot defined just before the first
    # exchange (``__embedded_owner_user``: defined by this slot and not removed yet), then removes it. The secret lives
    # here only, never in a log, a repr or an error.
    __embedded_owner: bool = True
    __embedded_owner_user: bool = False
    __embedded_owner_secret: str | None = None

    # The settings generation (v0.29.0): "these settings are still the ones this connection serves". Bumped only by
    # _retire_server_clients() — add_connection() with other settings, remove_connection() of a named connection —
    # never by set_connection(), unset_connection() or the setters, which keep their v0.28.0 tolerance. A client
    # opening, an open transaction and a change feed compare it with the one they started under.
    __generation: int = 0

    # Connection resilience (v0.51.0). ``reconnect`` is ``True``, ``False`` or a ReconnectPolicy and ``renew_access`` a
    # bool, as given to set_connection()/add_connection() (get_config() returns them). The settings epoch is bumped by
    # set_connection() and by every setter (set_url … set_database), with or without their ``reconnect=True``: a
    # client records the epoch it was built under, so one built under older settings is not kept across a reconnect.
    # The listeners of on() and their lock, the lock of the stored session and the renewal in progress belong to the
    # connection too.
    __reconnect: bool | ReconnectPolicy = True
    __renew_access: bool = True
    __listeners: dict[str, list[Callable[..., Any]]] = {}
    __listener_lock: threading.Lock = threading.Lock()
    __settings_epoch: int = 0
    __session_lock: threading.Lock = threading.Lock()
    __renewing: Any = None

    #: How long :meth:`reconnect` (and every other replacement of a client: :meth:`invalidate`, an HTTP 401) keeps the
    #: previous client for the requests still in progress on it before it is closed, in seconds (v0.51.0, the full
    #: SurrealDB-ORM's name and value).
    _reconnect_drain_timeout: ClassVar[float] = 30.0

    #: The connection ``async with SurrealDBConnectionManager():`` resolved on entry, closed on exit.
    _target: "type[SurrealDBConnectionManager]"

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self._target.close_connection()

    async def __aenter__(self) -> Any:
        self._target = SurrealDBConnectionManager._manager_for()
        return await self._target.get_client()

    # ------------------------------------------------------------------
    # Routing (v0.29.0)
    # ------------------------------------------------------------------

    @classmethod
    def _route(
        cls, name: str | None = None, *, policy: _Policy, unknown_name: _UnknownName = "raise"
    ) -> "type[SurrealDBConnectionManager] | None":
        """The connection class a routed classmethod called on *cls* runs on.

        An explicit *name* wins; a connection class resolves to itself, so internal calls never re-route; on the
        router, ``"default"`` is the default connection and every other policy the current one: the ``using()``
        override, else ``"default"``. Never takes ``_REGISTRY_LOCK``: one ``dict`` lookup.

        :param unknown_name: ``"ignore"`` answers ``None`` instead of raising ``ValueError`` for a name that is not
            registered, explicit or the active override removed meanwhile (``close_connection`` alone).
        :raises TypeError: *name* is not a ``str``.
        :raises ValueError: *name* is empty; *name*, or the active override, is not a registered connection.
        """
        if name is None:
            if cls._connection_name is not None:
                return cls
            active = None if policy == "default" else _ACTIVE.get()
            if active is None:
                return _REGISTRY["default"]
            name = active
        else:
            name = check_name(name)
        connection = _REGISTRY.get(name)
        if connection is None:
            if unknown_name == "ignore":
                return None
            raise ValueError(f"Unknown connection: {name!r}. Register it with add_connection() first.")
        return connection

    @classmethod
    def _manager_for(cls, name: str | None = None) -> "type[SurrealDBConnectionManager]":
        """The connection class of *name*, else of the current connection: the one resolver other modules use.

        :raises TypeError: *name* is not a ``str``.
        :raises ValueError: *name* is empty or not a registered connection.
        """
        connection = cls._route(name, policy="current")
        assert connection is not None  # unknown_name="raise" never answers None
        return connection

    @classmethod
    def _register_for_block(cls, name: str) -> "tuple[type[SurrealDBConnectionManager], bool]":
        """The connection class an ``embedded_database(connection=name)`` block runs on (private, for
        :mod:`surreal_orm_lite.testing`): the registered class and ``False``, or — a name that is not registered — a
        new unconfigured class registered under *name* and ``True``, which the caller unregisters after the block
        (:func:`_unregister_block`). Unconfigured, it is not listed by :meth:`list_connections` until the block sets
        its URL. The caller checked *name*."""
        with _REGISTRY_LOCK:
            connection = _REGISTRY.get(name)
            if connection is not None:
                return connection, False
            connection = _REGISTRY[name] = _new_connection_class(name)
        return connection, True

    # ------------------------------------------------------------------
    # The registry (v0.29.0) — not routed: each method acts on the name it is given
    # ------------------------------------------------------------------

    @classmethod
    def add_connection(
        cls,
        name: str,
        *,
        url: str,
        user: str | None = None,
        password: str | None = None,
        namespace: str,
        database: str,
        reconnect: bool | ReconnectPolicy = True,
        renew_access: bool = True,
    ) -> None:
        """Register a named connection (v0.29.0) — the full SurrealDB-ORM's ``add_connection()``.

        ::

            SurrealDBConnectionManager.add_connection(
                "analytics", url="ws://db.example.com/rpc", user="root", password="root",
                namespace="shop", database="analytics",
            )
            SurrealDBConnectionManager.add_connection("scratch", url="mem://", namespace="t", database="t")

        Nothing is opened here: each connection opens its own clients on first use, one per event loop (one for the
        whole process on the embedded engine), exactly as the default connection does. ``add_connection("default", …)``
        configures the default connection, as :meth:`set_connection` does, but validated.

        Validated before anything changes: *name* a non-empty ``str``; *url*, *namespace* and *database* non-empty;
        *user* and *password* required for a server URL (ws, wss, http, https) and optional on the embedded engine
        (kept and never sent, as with :meth:`set_connection`); a URL the installed SDK refuses raises at once.

        *reconnect* and *renew_access* (v0.51.0) are the connection's resilience settings, as for
        :meth:`set_connection`; they count as settings: another policy or renewal setting is a change.

        Registering a name again with the **same** settings changes nothing. With **different** settings (any of the
        five, or *reconnect*/*renew_access*), the ORM stops serving the old ones: the connection's stored session,
        stored-function signatures and lost-identity state are forgotten (as :meth:`set_connection` does), and its
        server clients are retired on every event loop — taken out of the cache, their cached query results dropped, their socket closed on their own loop —
        so the next call opens a client on the new settings. An embedded engine follows at the next call, as today (a
        new URL closes it and opens the new one; a new namespace or database resets its session).

        What the ORM itself holds on the old settings ends instead of reaching the old database:

        - a client still opening on them is closed unused (the embedded engine is closed only when its URL changed or
          the name was removed; otherwise it is kept and its session is selected again at the next call), and its
          caller gets a retryable ``SurrealDbConnectionError`` (retry the call);
        - live streams end on every event loop, as on :meth:`close_connection`;
        - a change feed (``changes()``) ends at its next read with a ``SurrealDbConnectionError``: its position belongs
          to the previous database (start a new one);
        - an open :meth:`transaction` is cancelled when its block ends and nothing is committed: it raises a
          ``SurrealDbConnectionError`` (open it again).

        A client the application obtained itself (:meth:`get_client`) before the call belongs to the application: on
        WebSocket it is closed and its next request raises ``SurrealDbConnectionError`` (it opens no socket); an HTTP
        client (it holds no socket) keeps the identity, namespace and database it was opened on — call :meth:`get_client` again; an embedded client is the
        connection's one in-process session: it follows a new namespace or database at the ORM's next call, but after a
        new URL or :meth:`remove_connection` it is the previous engine, closed, so stop using it, as
        after :meth:`close_connection`. :meth:`remove_connection` does all of this too.
        :meth:`set_connection` keeps its v0.28 tolerance (its open clients keep serving until :meth:`close_connection`
        or :meth:`reconnect`).

        :raises TypeError: *name* is not a ``str``; *reconnect* is not ``True``, ``False`` or a
            :class:`ReconnectPolicy`; *renew_access* is not a ``bool``.
        :raises ValueError: *name* empty; *url*, *namespace* or *database* empty; a server URL without user/password.
        :raises SurrealDbConnectionError: the installed SDK refuses *url* (``rocksdb://`` …), never retryable.
        """
        name = check_name(name)
        _check_resilience(reconnect, renew_access)
        if not url or not namespace or not database:
            raise ValueError(f"add_connection({name!r}) needs a non-empty url, namespace and database.")
        require_supported_url(url)
        if not is_embedded_url(url) and not (user and password):
            raise ValueError(
                f"add_connection({name!r}): a server URL needs user and password; only the embedded engine "
                "(mem://, surrealkv://<path> …) runs without them."
            )
        with _REGISTRY_LOCK:
            connection = _REGISTRY.get(name)
            if connection is None:
                connection = _REGISTRY[name] = _new_connection_class(name)
        # After the lock: never held while a method of a connection class runs.
        if connection._settings() == (url, user, password, namespace, database) and connection._resilience_settings() == (
            reconnect,
            renew_access,
        ):
            return
        connection.set_connection(
            url=url,
            user=user,
            password=password,
            namespace=namespace,
            database=database,
            reconnect=reconnect,
            renew_access=renew_access,
        )
        connection._retire_server_clients()

    @classmethod
    async def remove_connection(cls, name: str) -> None:
        """Unregister a named connection, forget its settings, session and signatures, then close its clients (every
        event loop, and its embedded engine) and end its live streams. What the ORM holds on it ends as on a
        re-registration with other settings (:meth:`add_connection`): a client still opening is closed unused (the
        embedded engine is closed only when its URL changed or the name was removed; otherwise it is kept and its
        session is selected again at the next call) and its caller gets a retryable ``SurrealDbConnectionError``, a
        change feed ends at its next read, an open :meth:`transaction` is cancelled when its block ends and nothing is
        committed. A call already under way on the name opens no new client on the old settings: one still waiting for
        the embedded engine while another thread held it raises ``ValueError("Connection not been set ('<name>').")``.
        A client the application obtained itself is its own, as after a re-registration: on WebSocket its next request
        raises ``SurrealDbConnectionError``, an HTTP client keeps its namespace and database, and an embedded client is the previous engine,
        closed, so stop using it, as after :meth:`close_connection`. A no-op for a name that is not
        registered (after the name's type check). ``remove_connection("default")`` is :meth:`unset_connection`,
        unchanged (the default is never unregistered). A model routed to a removed name raises ``ValueError`` at its next
        database call. The name is free again as soon as this is called: an ``add_connection()`` of it, even while the old one
        is closing, registers a new connection.

        :raises TypeError: *name* is not a ``str``.
        :raises ValueError: *name* is empty.
        """
        name = check_name(name)
        if name == "default":
            await _REGISTRY["default"].unset_connection()
            return
        # Unregistered first, so a concurrent add_connection(name) registers a new class instead of configuring the
        # one about to be closed. Accepted until the old class has closed: a store it holds still refuses the new
        # one, and a live stream the new class starts on another thread's loop in that window may be ended by the old
        # class's release scheduled on that loop (owners are names).
        with _REGISTRY_LOCK:
            connection = _REGISTRY.pop(name, None)
        if connection is None:
            return
        # Settings cleared before the generation bump, as add_connection() writes the new ones before it: a call that
        # reads the new generation (another thread let through the embedded guard during the removal, say) reads no
        # settings and opens nothing; one that read the old generation is refused when it publishes its client,
        # or published it before the bump, and the retirement below or unset_connection() closes it.
        connection._clear_settings()
        connection._retire_server_clients()
        await connection.unset_connection()

    @classmethod
    def get_config(cls, name: str = "default") -> ConnectionConfig | None:
        """The settings of a registered connection, as an immutable :class:`ConnectionConfig` (the password is kept out
        of its ``repr``); ``None`` for a name that is not registered, or for ``"default"`` while it is not completely
        configured (:meth:`is_connection_set` false).

        :raises TypeError: *name* is not a ``str``.
        :raises ValueError: *name* is empty.
        """
        name = check_name(name)
        connection = _REGISTRY.get(name)
        if connection is None or (name == "default" and not connection.is_connection_set()):
            return None
        url, user, password, namespace, database = connection._settings()
        reconnect, renew_access = connection._resilience_settings()
        return ConnectionConfig(
            cast(str, url), user, password, cast(str, namespace), cast(str, database), reconnect, renew_access
        )

    @classmethod
    def list_connections(cls) -> list[str]:
        """The registered names, in registration order: ``"default"`` first while it is configured (its URL set)."""
        return [name for name, connection in list(_REGISTRY.items()) if connection.get_url() is not None]

    @classmethod
    @contextlib.asynccontextmanager
    async def using(cls, name: str) -> AsyncIterator[None]:
        """Run a block of code against a named connection (v0.29.0) — the full SurrealDB-ORM's ``using()``.

        ::

            async with SurrealDBConnectionManager.using("archive"):
                old = await Order.objects().filter(year=2020).exec()     # read in "archive"
                await SurrealDBConnectionManager.signin(username="ops", password="…")   # "archive"'s session

        Inside the block every model — whatever its ``model_config`` connection — and every manager method that talks
        to a database use *name*: the method's explicit ``name`` argument wins (:meth:`get_client`,
        :meth:`close_connection`, :meth:`transaction`), :meth:`set_connection` and :meth:`unset_connection` keep acting
        on the default connection, and :meth:`close_all_connections` on every one. Async-safe: the override is a
        ``contextvars.ContextVar``, so concurrent tasks each see their own block. A task created inside the block
        keeps the override for its whole life, even after the block exits; ``asyncio.to_thread`` carries it, a new
        thread does not. Blocks nest; the outer override is back after the inner block, also on an exception. Live
        streams and change feeds started inside the block keep its connection for their whole life.

        A coroutine method resolves its connection when it starts running, a plain method or a context-manager
        factory (:meth:`transaction`, :meth:`ephemeral_client`) when it is called: ``await get_client()`` and ``async
        with transaction():`` written inside the block both act on its connection.

        :raises TypeError: *name* is not a ``str``.
        :raises ValueError: *name* is empty, or not a registered connection — at entry, before the block runs.
        """
        name = check_name(name)
        connection = _REGISTRY.get(name)
        # Listed by list_connections(): registered and configured (the default is registered from the start).
        if connection is None or connection.get_url() is None:
            raise ValueError(f"Unknown connection: {name!r}. Register it with add_connection() first.")
        token = _ACTIVE.set(name)
        try:
            yield
        finally:
            _ACTIVE.reset(token)

    @classmethod
    def get_active_connection_name(cls) -> str | None:
        """The name ``using()`` set for the running code, or ``None`` outside any block (v0.29.0)."""
        return _ACTIVE.get()

    @classmethod
    @_routed("current")
    def _settings(cls) -> tuple[str | None, str | None, str | None, str | None, str | None]:
        """The connection's ``(url, user, password, namespace, database)``: what "the same settings" compares."""
        return (cls.__url, cls.__user, cls.__password, cls.__namespace, cls.__database)

    @classmethod
    @_routed("current")
    def _resilience_settings(cls) -> tuple[bool | ReconnectPolicy, bool]:
        """The connection's ``(reconnect, renew_access)`` (v0.51.0), as given to :meth:`set_connection`."""
        return (cls.__reconnect, cls.__renew_access)

    @classmethod
    @_routed("current")
    def _settings_epoch(cls) -> int:
        """The connection's settings epoch (v0.51.0): bumped by :meth:`set_connection` and every setter."""
        return cls.__settings_epoch

    @classmethod
    @_routed("current")
    def _bump_settings_epoch(cls) -> None:
        """Mark the connection's settings as changed (v0.51.0): a client built before is not kept across a reconnect."""
        cls.__settings_epoch += 1

    @classmethod
    @_routed("current")
    def _settings_generation(cls) -> int:
        """The connection's settings generation: the one way other modules read it (change feeds)."""
        return cls.__generation

    @classmethod
    @_routed("current")
    def _retire_server_clients(cls) -> None:
        """Stop serving the connection's previous settings: bump its generation, end its live readers on every
        event loop and retire its server clients on every loop.

        Synchronous, with or without a running event loop (``add_connection()`` may run at import time). Each loop's
        client is taken out of the cache, its query-cache scope retired, and the client **retired**
        (``_client.retire``, closed on its own loop), as :meth:`_discard_dead_client` does, so a WebSocket client the
        application kept fails on its next request instead of reopening an anonymous socket (an HTTP client holds no
        socket: it is only dropped, and the ORM's own holders are stopped by the generation). A closed loop's client is
        just dropped. The embedded slot is not touched: it follows the new settings at the next call.
        """
        cls.__generation += 1
        close_all_subscribers(owner=cls._connection_name, every_loop=True)
        try:
            running: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        for loop, client in list(cls.__clients.items()):
            cls.__clients.pop(loop, None)
            _cache.retire_client(client)
            reason = _settings_retired_text(cls._connection_name)
            # At once, from any thread: whatever request it is asked next, it refuses.
            _client.refuse(client, reason)
            if loop is running:
                _spawn_retire(client, reason)
            elif not loop.is_closed():
                # Closed meanwhile: the socket goes with that loop.
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(_spawn_retire, client, reason)

    @classmethod
    @_routed("default")
    def set_connection(
        cls,
        url: str,
        user: str | None = None,
        password: str | None = None,
        namespace: str | None = None,
        database: str | None = None,
        *,
        reconnect: bool | ReconnectPolicy = True,
        renew_access: bool = True,
    ) -> None:
        """
        Set the connection kwargs for the SurrealDB instance.

        Nothing is validated here: a missing setting makes :meth:`is_connection_set` false and the next
        :meth:`get_client` raise ``ValueError("Connection not been set.")``.

        A server URL (``ws://``, ``wss://``, ``http://``, ``https://``) needs every setting. An **embedded** URL
        — the official SDK's in-process engine: ``mem://``, ``surrealkv://<path>`` and the other schemes the SDK
        routes to it (:meth:`is_embedded`) — needs only the namespace and database: ``user`` and ``password``
        are optional there and **never sent** (the engine has no system user on a fresh database, and its
        anonymous session is the in-process owner). They are kept, so one configuration switches between a
        server and ``mem://`` by its URL alone.

        A URL the installed SDK refuses (``rocksdb://`` with SDK 2.0.0, a typo) is accepted here too and
        reported by the next :meth:`get_client` with a ``SurrealDbConnectionError`` quoting the SDK.

        :param url: The URL of the SurrealDB server, or of the SDK's in-process engine.
        :param user: The user to sign in as (server URLs; ignored by the embedded engine).
        :param password: That user's password (server URLs; ignored by the embedded engine).
        :param namespace: The namespace to use.
        :param database: The database to use.
        :param reconnect: How a WebSocket connection reconnects after its socket drops (v0.51.0): ``True`` for the
            SDK's default policy (``ReconnectPolicy()``), a :class:`ReconnectPolicy` for that policy, ``False`` for the
            v0.50.x behaviour (the ORM replaces a dropped client at the next call). Ignored for HTTP and embedded URLs.
        :param renew_access: Whether access is renewed (v0.51.0). ``True``: the SDK renews the configured identity
            before its token expires; the ORM renews the stored session with its refresh token when the server refuses
            its access token (SurrealDB 3.x); a request the server refused over HTTP with 401 is made once more, on a
            new client signed in afresh, or once the stored session is renewed (a 401 means nothing ran). ``False``:
            none of that, as in v0.50.x — the ORM spends the stored refresh token only in :meth:`refresh_tokens`.
            Ignored on embedded URLs.
        :raises TypeError: *reconnect* is not ``True``, ``False`` or a :class:`ReconnectPolicy`, or *renew_access* is
            not a ``bool``; nothing is changed.
        """
        _check_resilience(reconnect, renew_access)
        cls.__url = url
        cls.__user = user
        cls.__password = password
        cls.__namespace = namespace
        cls.__database = database
        cls.__reconnect = reconnect
        cls.__renew_access = renew_access
        cls._bump_settings_epoch()
        # Re-pointing the manager is an explicit choice of identity: it ends a lost-identity state.
        cls.__lost_identity.clear()
        # Signatures belong to the server that declared them; re-pointing the connection must
        # not hand stale ones to the new one. A JWT is bound even more tightly — to a server,
        # namespace, database and access method — so it is dropped for the same reason, and
        # the alternative is a replay failure surfacing from an unrelated ORM call later.
        cls.clear_session()
        cls.clear_function_signature_cache()

    @classmethod
    @_routed("default")
    async def unset_connection(cls) -> None:
        """
        Clear all connection settings and close the connection (every loop's, and the embedded
        engine's: a ``mem://`` database is discarded).
        """
        cls._clear_settings()
        await cls.close_all_connections()

    @classmethod
    @_routed("current")
    def _clear_settings(cls) -> None:
        """Forget the connection's settings and what belongs to them: the stored session, the stored-function
        signatures and the lost-identity state. Closes nothing: :meth:`unset_connection` closes afterwards.

        :meth:`remove_connection` runs it before the generation bump (:meth:`_retire_server_clients`), as
        :meth:`add_connection` writes the new settings before it: whoever reads the new generation never reads the
        old settings.
        """
        cls.__url = None
        cls.__user = None
        cls.__password = None
        cls.__namespace = None
        cls.__database = None
        cls.__reconnect = True
        cls.__renew_access = True
        cls._bump_settings_epoch()
        cls.clear_session()
        cls.clear_function_signature_cache()
        cls.__lost_identity.clear()

    @classmethod
    @_routed("current")
    def is_connection_set(cls) -> bool:
        """
        Check if the connection kwargs are set: URL, namespace and database, and — for a server URL — user
        and password (the embedded engine signs nobody in).

        :return: True if the connection kwargs are set, False otherwise.
        """
        url = cls.__url
        # bool() on each side: a bare ``and`` chain would return one of the strings, not a bool.
        return bool(url and cls.__namespace and cls.__database) and (
            is_embedded_url(url) or bool(cls.__user and cls.__password)
        )

    @classmethod
    @_routed("current")
    def is_embedded(cls) -> bool:
        """Whether the configured URL addresses the SDK's in-process engine (``mem://``, ``surrealkv://<path>`` …).

        False when no URL is configured. The capability check for code that must run on both kinds of connection
        (live queries, model auth without ``bind``, ``changes(since=<datetime>)`` are not available embedded).
        """
        return is_embedded_url(cls.__url)

    @classmethod
    @_routed("current")
    def __prune_dead_loops(cls) -> None:
        """Drop cached clients whose loop is closed.

        The client cannot be closed from here — ``close()`` would have to be awaited on the
        loop that is already gone — so the reference is dropped and the socket released when
        the loop is finalised.
        """
        dead = [loop for loop in list(cls.__clients) if loop.is_closed()]
        for loop in dead:
            client = cls.__clients.pop(loop, None)
            if client is not None:
                _cache.retire_client(client)
                _client.refuse(client, _CLOSED_LOOP_TEXT)
            logger.debug("Dropped the cached SurrealDB client of a closed event loop.")

    @classmethod
    @_routed("current")
    def require_connection(cls) -> None:
        """Raise the canonical error if no connection has been configured.

        One owner for this check, so the wording stays identical everywhere it is raised —
        :meth:`get_client`, :meth:`ephemeral_client` and the model-level auth entry points all
        call it, and the tests match the literal string.

        A URL the installed SDK refuses is reported first, whatever else is missing: the
        ``SurrealDbConnectionError`` quoting the SDK says what to fix, "not been set" would not.

        On a named connection (v0.29.0) the text names it — ``"Connection not been set ('archive')."`` — and the
        default connection keeps ``"Connection not been set."`` exactly.

        :raises SurrealDbConnectionError: the configured URL is one the SDK refuses (never retryable).
        :raises ValueError: a setting is missing.
        """
        require_supported_url(cls.__url)
        if not cls.is_connection_set():
            if cls._connection_name in (None, "default"):
                raise ValueError("Connection not been set.")
            raise ValueError(f"Connection not been set ({cls._connection_name!r}).")

    @classmethod
    @_routed("current")
    async def _open_client(cls, *, signin_as_configured: bool) -> Any:
        """Open one SDK client on the configured URL/namespace/database.

        The single owner of the open handshake, so its quirks — ``connect()`` only for
        WebSocket, ``use()`` after signin — live in one place rather than being re-derived by
        every caller that needs a connection.

        A failure closes whatever was half-opened before raising: ``connect()`` can succeed and
        ``use()`` still fail, and leaving that socket behind leaks one live connection per
        attempt against a flaky server.

        Every client opened here — WebSocket, HTTP and embedded — reads degenerate geometries and
        out-of-range datetimes as in 0.40.x through the read hook of ``decoding.py`` (#235), installed as
        soon as the client is built, before ``connect()``. Only these clients get it: a client the
        application builds itself with ``AsyncSurreal`` keeps the SDK's behaviour.

        Like every way the ORM gets a client, it marks the ORM writes in progress as having reached the database
        (``cache.reaching()``, issue #325).

        SDK 3.0 (v0.50.0): a server client is built without query streaming (:func:`_new_sdk_client`). v0.51.0: a
        client signed in as the configured user is signed in by the SDK from the credentials it is built with
        (``auth=``, :func:`_configured_provider`) — WebSocket when it connects, HTTP before its first request — and
        renewed by it before its token expires (``renew_access``); the ORM never signs it in by hand. A shared
        WebSocket client reconnects through the SDK with the connection's policy (``reconnect=``), behind the guard of
        ``_client.guard``: after a reconnect, no request runs before the server confirmed the identity the manager put
        on the client. With ``reconnect=False`` it refuses every request once its connection drops, as in v0.50.0.
        Anonymous clients never reconnect. A server outside the versions the SDK supports raises a
        ``SurrealDbConnectionError`` naming its version, not retryable, chained to the SDK's ``UnsupportedVersionError``.

        On an **embedded** URL the SDK's constructor opens the in-process engine and ``connect()``
        takes no argument; nobody is signed in, whatever *signin_as_configured* says: the engine
        has no system user on a fresh database, and its session starts as the in-process owner. Without the optional
        extension (``surreal-orm-lite[embedded]``) the error names it, not retryable.

        :param signin_as_configured: sign in as the configured user (server URLs): a shared client of the
            connection. ``False`` yields an **anonymous** client, ready to be authenticated as somebody else, built
            as in v0.50.0.
        :raises SurrealDbConnectionError: the client cannot be opened; on an embedded URL the error
            quotes the engine's own message and is never retryable (a bad path stays bad).
        """
        _cache.reaching()
        assert cls.__url is not None
        assert cls.__namespace is not None
        assert cls.__database is not None

        # Every setting is read before the first await, so the client is built from one consistent
        # snapshot — the one _connect_for_loop() fingerprints just before calling this.
        url, namespace, database = cls.__url, cls.__namespace, cls.__database
        user, password = cls.__user, cls.__password
        renew_access, epoch = cls.__renew_access, cls.__settings_epoch
        embedded = is_embedded_url(url)
        shared = signin_as_configured and not embedded
        websocket = url.startswith(("ws://", "wss://"))
        policy = _reconnect_policy(cls.__reconnect) if shared and websocket else None
        client: Any = None
        # The state the configured credentials ask whether to sign the client in (set once it is installed).
        states: list[_client.ClientState] = []
        try:
            if shared:
                assert user is not None
                assert password is not None
                client = _new_sdk_client(
                    url,
                    embedded=False,
                    auth=_configured_provider(
                        user, password, declines=lambda: bool(states) and states[0].declines_configured()
                    ),
                    renew_access=renew_access,
                    reconnect=policy,
                )
            else:
                client = _new_sdk_client(url, embedded=embedded)
            # Degenerate geometries and out-of-range datetimes are read as in 0.40.x (``decoding.py``); ``install``
            # is a no-op once the SDK reads them itself (capability probes), or has another layout.
            _decoding.install(client)
            guarded = None
            if shared:
                # Before connect(): from its first event on, the guard follows the client's connection (v0.51.0).
                # HTTP clients only keep their state.
                guarded = _client.guard(client, sdk_reconnect=policy is not None, epoch=epoch, dropped=_DROPPED_TEXT, owner=cls)
                tracked = _client.track(client, epoch=epoch, owner=cls, renew_access=renew_access, user=user)
                states.extend(state for state in (guarded, tracked) if state is not None)
            if embedded:
                await client.connect()
            # WebSocket connections require explicit connect(); a shared one signs in as the configured user there.
            elif websocket:
                await client.connect(url)
                if guarded is None or policy is None:
                    # From here, a drop makes every request on this client fail, never reopen a socket.
                    _client.refuse_on_drop(client, _DROPPED_TEXT)
            # Over HTTP, this first request signs a shared client in as the configured user.
            await client.use(namespace, database)
        except Exception as e:
            if embedded:
                if client is not None:
                    with contextlib.suppress(Exception):
                        await client.close()
                if isinstance(e, UnsupportedEngineError | ImportError):
                    # SDK 3.0: the engine is the optional extra; its parser still routes the URL without it.
                    missing = SurrealDbConnectionError(ENGINE_MISSING)
                    missing.retryable = False
                    raise missing from e
                error = SurrealDbConnectionError(f"Can't open the embedded database {url!r}: {e}")
                error.retryable = False
                raise error from e
            logger.warning(f"Can't get connection: {e}")
            # Before the close: a closed client reads as dead (its reader is gone), whatever failed. A server that
            # answered (the configured credentials refused, the namespace refused) answers the same next time, even
            # when the SDK closed the client itself on that answer.
            retryable = not isinstance(e, ServerError) and is_connection_failure(e, client)
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.close()
            if isinstance(e, UnsupportedVersionError):
                # SDK 3.0 checks the server's version when it connects: the server lines the ORM supports are the SDK's.
                unsupported = SurrealDbConnectionError(
                    f"SurrealDB {e.version} is not supported by surrealdb SDK 3.x ({e.minimum} to {e.maximum} excluded)."
                )
                unsupported.retryable = False
                raise unsupported from e
            error = SurrealDbConnectionError("Can't connect to the database.")
            # Kept as SurrealDbConnectionError for every caller, but a server that *answered*
            # — the configured credentials rejected, the namespace refused — will answer the same
            # on the next attempt, so the reconnect loops (v0.21.0) must not retry it.
            error.retryable = retryable
            raise error from None
        except BaseException:
            # A cancellation (a stream stopped mid-reconnect) must not leave a socket behind.
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.close()
            raise
        return client

    @classmethod
    @_routed("current")
    async def get_client(cls, name: str | None = None) -> Any:
        """
        Connect to the SurrealDB instance, reusing this event loop's client.

        With *name* (v0.29.0), the client of that registered connection (:meth:`add_connection`); without it, the
        current connection's: the innermost ``using()`` block's, else the default one.
        *name* is accepted in code and by type checkers but hidden from ``inspect.signature()``, so a framework that
        fills parameters from a request (FastAPI ``Depends(SurrealDBConnectionManager.get_client)``) never lets request
        data choose the connection, as in v0.28.

        Each event loop gets its own connection: a client belongs to the loop it was created
        on, so a cached one is only ever handed back to that same loop (issue #163).

        A dropped WebSocket is replaced by a new connection, signed in and with the stored
        session replayed (v0.21.0) — unless the dead one ran as an identity a reconnect cannot
        restore (``signin``/``signup``/``authenticate`` with ``store=False``). Then nothing on this
        loop is answered as the configured user until the application chooses: sign in or
        authenticate again, ``invalidate()``, or ``reconnect()``/``close_connection()``.

        On an **embedded** URL (:meth:`is_embedded`) the engine runs in this process and is not
        bound to a loop, so there is **one client for the whole process**, handed to every event
        loop and thread; concurrent first calls open exactly one engine. It is opened without
        signing anybody in (the anonymous session is the in-process owner), and the stored session,
        if any, is replayed as on a server. When the configured namespace or database differs from
        the one the engine last selected, the shared session is reset on the same engine — back to
        the owner, then the new selection — and the stored session ends (a token belongs to the
        database it was issued for): no data is lost. When the configured embedded URL changes, the
        previous engine is closed and the new one opened.

        :return: The SurrealDB instance.
        :raises SurrealDbConnectionError: the configured URL is one the installed SDK refuses
            (``rocksdb://`` with SDK 2.0.0, a typo) — checked before any cached client is handed back,
            and never retryable — or the connection cannot be opened (embedded: "Can't open the
            embedded database …"), or the embedded selection cannot be reset ("Can't select namespace
            …": the engine is kept, and the next call tries again).
        :raises SurrealDbAuthenticationError: in that lost-identity state (server URLs), or when the
            stored session is refused on a new connection (it is then forgotten).
        :raises SurrealDbConnectionError: the connection was registered again with other settings, or removed, while
            its client was opening (retryable: retry the call).
        :raises TypeError: *name* is not a ``str``.
        :raises ValueError: if no connection has been configured; *name* is empty or not a registered connection.
        """
        return await cls._acquire_client()

    @classmethod
    @_routed("current")
    async def _acquire_client(
        cls,
        *,
        restoring_identity: bool = False,
        still_wanted: Callable[[], bool] | None = None,
    ) -> Any:
        """:meth:`get_client`, with the two knobs the ORM's own callers need.

        :param restoring_identity: the caller is about to set the connection's identity itself
            (signin, signup, authenticate, invalidate), so a lost-identity state does not block it.
        :param still_wanted: for a background reconnect — checked again just before a new client
            is published, so a connection the application closed meanwhile is not reopened behind
            its back. Not used on an embedded URL: an in-process client never drops.

        Issue #325: an ORM write in progress that asks for a client counts as having reached the database
        (``cache.reaching()``), whatever it raises afterwards.
        """
        _cache.reaching()
        loop = asyncio.get_running_loop()
        cls.__prune_dead_loops()
        # Before the per-loop fast path: once the URL changed to one the SDK refuses (set_url()),
        # the client cached for the previous URL must not be handed back as if it were its client.
        require_supported_url(cls.__url)
        if is_embedded_url(cls.__url):
            # The lost-identity checks do not apply: an in-process client never drops.
            client = await cls._acquire_embedded_client()
            if client is not None:
                return client
            # The URL was re-pointed at a server while this call waited for the embedded guard:
            # serve the configuration as it is now.
            return await cls._acquire_client(restoring_identity=restoring_identity, still_wanted=still_wanted)
        if not restoring_identity and loop in cls.__lost_identity:
            raise cls._lost_identity_error(cls._connection_name)

        existing = cls.__clients.get(loop)
        if existing is not None and not is_dead(existing):
            return existing

        lock = cls.__open_locks.get(loop)
        if lock is None:
            lock = cls.__open_locks[loop] = asyncio.Lock()
        async with lock:
            # Whoever held the lock before us may have opened the client already.
            existing = cls.__clients.get(loop)
            if existing is not None and not is_dead(existing):
                return existing
            if existing is not None:
                stamp = cls._identity_of(existing)
                await cls._discard_dead_client(loop, existing)
                if stamp is not None and not stamp[1]:
                    cls.__lost_identity.add(loop)
            if not restoring_identity and loop in cls.__lost_identity:
                raise cls._lost_identity_error(cls._connection_name)
            return await cls._connect_for_loop(loop, still_wanted)

    @staticmethod
    def _lost_identity_error(connection: str | None) -> SurrealDbAuthenticationError:
        """The lost-identity error of *connection*: named for a named connection (v0.29.0), the v0.28.0 text for the
        default one (``"default"`` or ``None``)."""
        named = "" if connection in (None, "default") else f" {connection!r}"
        return SurrealDbAuthenticationError(
            f"The SurrealDB connection{named} on this event loop dropped while it was authenticated as an "
            "identity the connection manager does not store (signin/signup/authenticate with "
            "store=False), so a new connection cannot restore it — and answering as the configured "
            "user instead would silently change privileges. Sign in or authenticate again, call "
            "invalidate(), or reconnect()/close_connection() to continue as the configured user."
        )

    @classmethod
    @_routed("current")
    def _identity_restored(cls) -> None:
        """The application set this loop's server identity itself: a lost-identity state is over.

        Not called for an identity set on the embedded engine's session: it says nothing about the server identity
        the loop should come back as.
        """
        with contextlib.suppress(RuntimeError):
            cls.__lost_identity.discard(asyncio.get_running_loop())

    @classmethod
    @_routed("current")
    async def _discard_dead_client(cls, loop: asyncio.AbstractEventLoop, client: Any) -> None:
        """Forget a client whose WebSocket dropped, so the next caller gets a working one.

        Live-query readers are deliberately **not** released here: each one already learnt of
        the drop from the SDK's receive task, and decides on its own whether to resubscribe. Their
        uuids are recorded as dead, so a late ``subscribe_live()`` on one ends at once instead of
        waiting on the new connection for a subscription that no longer exists.

        The client is **retired** (``_client.retire``): SDK 3.0 would open a fresh, anonymous socket for any request
        made on it once its socket is gone, so a stale reference to it (an open transaction, a client the application
        kept) refuses every request with a ``SurrealDbConnectionError`` instead, and its transport is closed — the
        server then drops the session and its live queries, even when the receive loop ended with the socket open.
        """
        if cls.__clients.get(loop) is client:
            cls.__clients.pop(loop, None)
        _cache.retire_client(client)
        logger.info("The SurrealDB WebSocket connection dropped; opening a new one.")
        uuids = [key for candidate in (client, getattr(client, "_connection", None)) for key in _live_keys(candidate)]
        await _client.retire(client, _DROPPED_TEXT, retryable=True)
        for key in uuids:
            mark_killed(key)

    # ------------------------------------------------------------------
    # Status and events (v0.51.0)
    # ------------------------------------------------------------------

    @classmethod
    @_routed("current")
    def get_status(cls) -> ConnectionStatus:
        """Where this event loop's client of the current connection is — the full SurrealDB-ORM's connection status.

        ::

            if SurrealDBConnectionManager.get_status() == "reconnecting":
                ...  # the requests made now wait for the connection to come back

        ``"disconnected"`` without a client on this loop (none opened yet, closed, or one that refuses its requests
        after a drop: the next call opens a new one); a WebSocket client's status as the SDK reports it
        (``"connecting"``, ``"reconnecting"``, ``"connected"``); ``"connected"`` for a cached HTTP client and for the
        open embedded engine (one for the process). Never opens a client. A method, not a property: class-level
        properties are not supported on Python 3.13 and later.
        """
        if is_embedded_url(cls.__url):
            # The SDK's embedded client is a WebSocket client class whose status never leaves "disconnected".
            return "disconnected" if cls.__embedded_client is None else "connected"
        client = cls._cached_client()
        return "disconnected" if client is None else _client.status_of(client)

    @classmethod
    @_routed("current")
    def on(cls, event: ConnectionEvent, callback: Callable[..., Any]) -> Callable[[], None]:
        """Call *callback* each time *event* happens on the current connection; returns the function that stops it.

        ::

            stop = SurrealDBConnectionManager.on("reconnecting", lambda: log.warning("database connection lost"))
            ...
            stop()

        Registered on the connection — the ``using()`` block's, else the default one — for every **shared** WebSocket
        client it opens, on any event loop, now or later (the clients of :meth:`get_client`); never for the
        short-lived clients of :meth:`ephemeral_client`, of a model's ``signin()``/``signup()`` or of the sign-in
        exchange. The arguments of *callback*:

        - ``"connecting"`` (none): the SDK opens a socket;
        - ``"connected"`` (the server version, a ``str``): opened or reconnected (the SDK may send it more than once
          for one socket);
        - ``"reconnecting"`` (none): the socket dropped and the SDK reconnects (``reconnect=``);
        - ``"disconnected"`` (none): closed, or the SDK gave up; the next call opens a new client;
        - ``"error"`` (a :class:`~surreal_orm_lite.exceptions.SurrealORMError` whose ``__cause__`` is the SDK's
          error): a reconnect attempt or a renewal failed;
        - ``"auth"`` (:class:`~surreal_orm_lite.auth.AuthTokens`, or ``None`` once forgotten), over WebSocket and
          HTTP: the **stored session** changed — ``signin()``/``signup()``/``authenticate()`` with ``store=True``, a
          renewal by the ORM or by :meth:`refresh_tokens`, :meth:`revoke_tokens` (``refresh`` ``None``),
          :meth:`invalidate`, :meth:`clear_session`, a refused session forgotten. Announced by the ORM once per change;
          never for the configured user's sign-ins.

        Nothing is announced from a client the ORM retired, or that refuses its requests after a drop (the error of
        the give-up itself, which the SDK sends after ``"disconnected"``, included), nor on an embedded URL (no
        socket). The SDK's ``"using"`` event is not one of these: the ORM selects the namespace and database itself.

        *callback* runs at once, in the task or thread that noticed the change: keep it short. A coroutine function is
        scheduled as a task on that event loop instead. What it raises is logged (``surreal_orm_lite.connection_manager``)
        and ignored: a listener never breaks the connection, nor the listeners after it.

        :return: a function that unregisters this registration (calling it again does nothing).
        :raises ValueError: *event* is not one of the events above (nothing is registered).
        :raises TypeError: *callback* is not callable (nothing is registered).
        """
        if not isinstance(event, str) or event not in CONNECTION_EVENTS:
            raise ValueError(f"Unknown connection event {event!r}; expected one of {', '.join(CONNECTION_EVENTS)}.")
        if not callable(callback):
            raise TypeError(f"The listener must be callable, not {type(callback).__name__}.")
        lock = cls.__listener_lock
        listeners = cls.__listeners
        with lock:
            listeners.setdefault(event, []).append(callback)
        registered = [True]

        def unsubscribe() -> None:
            with lock:
                if not registered:
                    return
                registered.clear()
                callbacks = listeners.get(event, [])
                if callback in callbacks:
                    callbacks.remove(callback)

        return unsubscribe

    @classmethod
    @_routed("current")
    def _emit(cls, event: ConnectionEvent, *args: Any) -> None:
        """Call the connection's *event* listeners with *args* (:func:`~.resilience.call_listeners`)."""
        with cls.__listener_lock:
            callbacks = list(cls.__listeners.get(event, ()))
        if callbacks:
            call_listeners(callbacks, args, logger)

    @classmethod
    @_routed("current")
    def _guard_event(cls, event: str, args: tuple[Any, ...]) -> None:
        """A shared WebSocket client's status event or error, from its guard (``_client.GuardOwner``)."""
        if event in CONNECTION_EVENTS:
            cls._emit(cast(ConnectionEvent, event), *args)

    # ------------------------------------------------------------------
    # The post-reconnect check of a shared WebSocket client (v0.51.0, _client.GuardOwner)
    # ------------------------------------------------------------------

    @classmethod
    @_routed("current")
    def _guard_superseded(cls, client: Any, state: _client.ClientState) -> bool:
        """Whether the reconnected *client* is no longer what the connection serves: built under older settings, or
        stamped with the configured identity or the stored session while the connection now comes back as another
        one (a ``signin(store=True)``, ``clear_session()`` or ``invalidate()`` meanwhile, on any event loop)."""
        if state.epoch != cls.__settings_epoch:
            return True
        stamp = state.stamp
        return state.kind in ("configured", "stored") and (stamp is None or stamp.fingerprint != cls._replay_identity())

    @classmethod
    @_routed("current")
    async def _guard_replace(cls, client: Any) -> None:
        """Stop serving the reconnected *client* (:meth:`_discard_dead_client`): the next call gets a new client at
        the connection's identity and settings."""
        await cls._discard_dead_client(asyncio.get_running_loop(), client)

    @classmethod
    @_routed("current")
    async def _guard_lost(
        cls, client: Any, state: _client.ClientState, start: IdentityStamp | None
    ) -> BaseException | _client.Undecided | None:
        """*client* does not run as the identity the manager put on it (*start*, the stamp the check read) — after a
        reconnect, after an identity the SDK noted outside one, or, over HTTP, holding the configured identity's token
        instead of a session: decided by what that was, and by the stored session as it is now.

        - the stored session: put back on the client (``authenticate``), then confirmed; refused by the server, it is
          forgotten — unless another one was stored meanwhile — and the client replaced: every request of the
          reconnect raises ``SurrealDbAuthenticationError`` (the v0.21.0 rule for a refused replay);
        - a ``store=False`` identity: nothing can put it back (the manager keeps no such token), so the loop enters
          the lost-identity state (v0.28.0) and the client is replaced;
        - the configured identity: the client is replaced, with the retryable drop error.

        :return: ``None`` when the identity is back, else the error every request of the reconnect raises, or
            :class:`~._client.Undecided`.
        """
        loop = asyncio.get_running_loop()
        if state.kind == "stored":
            stored = cls._stored()
            if stored is None or (start is not None and start.fingerprint != cls._replay_identity()):
                await cls._discard_dead_client(loop, client)
                return _dropped_error()
            access = stored.access
            try:
                await client.authenticate(access)
            except Exception as exc:
                if is_connection_failure(exc, client) or isinstance(exc, SurrealDbConnectionError):
                    return _client.Undecided.NO_DECISION
                if cls._guard_moved(state, start):
                    return _client.Undecided.START_OVER
                outcome = await cls._renew_on_client(client, stored, exc)
                if isinstance(outcome, _client.Undecided):
                    return outcome
                if isinstance(outcome, tuple):
                    if cls._guard_moved(state, start):
                        return _client.Undecided.START_OVER
                    # Forgotten while it still is the session the server refused: a pair rotated since stays.
                    cls._forget_refused(outcome[0])
                    await cls._discard_dead_client(loop, client)
                    refused = SurrealDbAuthenticationError(_STORED_REFUSED_TEXT)
                    refused.__cause__ = outcome[1]
                    return refused
                access = outcome
            if cls._guard_moved(state, start):
                return _client.Undecided.START_OVER
            # In the step the identity call returned: the guard never sees it next to an older stamp.
            cls._stamp_identity(client, replayable=True, kind="stored", access=access)
            return None
        if state.kind == "unstored":
            cls.__lost_identity.add(loop)
            await cls._discard_dead_client(loop, client)
            return cls._lost_identity_error(cls._connection_name)
        await cls._discard_dead_client(loop, client)
        return _dropped_error()

    @classmethod
    @_routed("current")
    def _guard_moved(cls, state: _client.ClientState, start: IdentityStamp | None) -> bool:
        """Whether, since the post-reconnect check read *start*, the manager stamped the client again or the
        connection's identity changed (another session stored, or none, on any event loop): the check then starts
        over (:attr:`~._client.Undecided.START_OVER`), and finds the client superseded when its identity moved."""
        return state.stamp != start or (start is not None and start.fingerprint != cls._replay_identity())

    @classmethod
    @_routed("current")
    async def _renew_on_client(
        cls, client: Any, stored: AuthTokens, refusal: BaseException
    ) -> str | tuple[str, BaseException] | _client.Undecided:
        """After the reconnected *client* refused the *stored* session (*refusal*): renew it with the stored refresh
        token (``renew_access``, SurrealDB 3.x) and put the new access token on *client*.

        :return: the access token *client* now carries; or the access token the server refused last and why, when
            nothing more can be done (no refresh token, renewal refused or revoked, new token refused); or
            :attr:`~._client.Undecided.NO_DECISION` when a connection failed (the stored session is kept); or
            :attr:`~._client.Undecided.START_OVER` when the stored session is no longer *stored*'s identity once
            renewed: nothing is put on *client*.
        """
        if not (cls.__renew_access and stored.refresh is not None and _renews_sessions(client)):
            return stored.access, refusal
        try:
            renewed = await cls._renew_stored(stored)
        except SurrealDbConnectionError:
            return _client.Undecided.NO_DECISION
        except Exception as exc:
            return stored.access, exc
        if not (_same_identity(renewed.access, stored.access) and cls._stores_identity(stored.access)):
            return _client.Undecided.START_OVER
        try:
            await client.authenticate(renewed.access)
        except Exception as exc:
            if is_connection_failure(exc, client) or isinstance(exc, SurrealDbConnectionError):
                return _client.Undecided.NO_DECISION
            return renewed.access, exc
        return renewed.access

    @classmethod
    @_routed("current")
    def _guard_confirmed(cls, client: Any) -> None:
        """The server confirmed the reconnected *client*'s identity: a new query-cache scope, so nothing cached before
        the outage is served after it (the stamp stays)."""
        _cache.bind_scope(client)

    @classmethod
    @_routed("current")
    async def _http_refused(cls, client: Any, state: _client.ClientState, refused: SurrealDbConnectionError) -> Any:
        """The server refused a request of the shared HTTP *client* with 401 (``renew_access``): the client to make it
        on once more, or ``None`` to raise *refused* — decided by what the manager put on *client*.

        - the configured identity: a new client of this event loop, signed in afresh, published in place of *client*
          (:meth:`_replace_refused`);
        - the stored session: renewed with the stored refresh token, or taken as another task renewed it, then put on
          *client* (:meth:`_renew_refused`);
        - a ``store=False`` identity: never made again.
        """
        if state.kind == "configured":
            return await cls._replace_refused(client, state)
        if state.kind == "stored":
            return await cls._renew_refused(client, state, refused)
        return None

    @classmethod
    @_routed("current")
    async def _replace_refused(cls, client: Any, state: _client.ClientState) -> Any:
        """A new client in place of the configured *client* the server refused: built once, however many of
        *client*'s requests were refused (*state*'s ``replacement``), then *client* is closed once idle.

        :return: the new client, or ``None`` when the connection no longer serves *client* or the new client does not
            run as the configured identity (a session was stored meanwhile): the request is then not made again.
        :raises SurrealDbConnectionError: the new client could not be opened; *client* stays cached.
        """
        pending = state.replacement
        if pending is not None:
            try:
                return await asyncio.shield(pending)
            except asyncio.CancelledError:
                if pending.cancelled():
                    return None
                raise
            except Exception as exc:
                raise _client._copy_error(exc) from exc.__cause__
        pending = state.replacement = asyncio.get_running_loop().create_future()
        try:
            replacement = await cls._open_replacement(client)
        except BaseException as exc:
            state.replacement = None
            if isinstance(exc, Exception):
                pending.set_exception(exc)
            else:
                interrupted = SurrealDbConnectionError(_REPLACEMENT_INTERRUPTED)
                interrupted.retryable = True
                pending.set_exception(interrupted)
            pending.exception()  # retrieved here: the waiters, if any, get their own copy
            raise
        pending.set_result(replacement)
        return replacement

    @classmethod
    @_routed("current")
    async def _open_replacement(cls, client: Any) -> Any:
        """:meth:`_replace_refused`'s new client, opened and published under this event loop's open lock."""
        loop = asyncio.get_running_loop()
        lock = cls.__open_locks.get(loop)
        if lock is None:
            lock = cls.__open_locks[loop] = asyncio.Lock()
        async with lock:
            if cls.__clients.get(loop) is not client:
                return None  # replaced or closed meanwhile: nothing to replay on that the request was made for
            replacement = await cls._connect_for_loop(loop, replacing=client)
        cls._retire_replaced(client, _REPLACED_TEXT)
        stamp = cls._identity_of(replacement)
        return replacement if stamp is not None and stamp.kind == "configured" else None

    @classmethod
    @_routed("current")
    async def _renew_refused(cls, client: Any, state: _client.ClientState, refused: SurrealDbConnectionError) -> Any:
        """Put the stored session back on *client* after the server refused its access token (HTTP 401).

        When the stored access token still is the one *client* sent, it is renewed with the stored refresh token
        (:meth:`_renew_stored`, 3.x); otherwise another task renewed it already. Without a stored refresh token, or
        once the stored session is another identity, the request is not made again and the session is kept.

        Every await is followed by the same check as before it: *client*'s stamp unchanged and the stored session
        still the identity the request was made for. Another identity call meanwhile (``signin``, ``authenticate``,
        ``invalidate``, ``clear_session``, on any event loop) wins: the request is not made again, nothing is stamped,
        and the token put on *client* by this call is taken back when nobody set another one since.

        :return: *client*, carrying the stored access token, or ``None``.
        :raises SurrealDbConnectionError: *refused*, raised from the renewal's ``SurrealDbAuthenticationError`` (no
            refresh token left, refused, revoked, another session stored meanwhile) or from the server refusing the
            renewed token; or the renewal's own connection error, ``may_have_run=False`` (a 401 means nothing ran).
        """
        stored = cls._stored()
        if stored is None or stored.refresh is None or not _renews_sessions(client):
            return None
        if state.expected != key_hash(identity_key(stored.access)):
            return None  # another identity is stored now: the request was made for the previous one
        start = state.stamp
        access = stored.access
        if access == getattr(client, "token", None):
            try:
                access = (await cls._renew_stored(stored)).access
            except SurrealDbAuthenticationError as exc:
                raise refused from exc
            except SurrealDbConnectionError as exc:
                exc.may_have_run = False
                raise
            if state.stamp != start or not (_same_identity(access, stored.access) and cls._stores_identity(access)):
                return None
        # See authenticate(): the SDK's HTTP client stamps the token before sending; a refusal puts it back.
        previous = getattr(client, "token", None)
        try:
            await client.authenticate(access)
        except Exception as exc:
            _put_back(client, access, previous)
            raise refused from exc
        if state.stamp != start or not cls._stores_identity(access):
            _put_back(client, access, previous)
            return None
        cls._stamp_identity(client, replayable=True, kind="stored", access=access)
        return client

    @staticmethod
    def _fingerprint(url: str | None, namespace: str | None, database: str | None, user: str | None, token: str | None) -> str:
        """The identity a connection built from these settings comes back as — hashed, so no
        credential is kept twice.

        The stored *token* counts by its identity key (v0.51.0, :func:`~.resilience.identity_key`): a renewed token of
        the same user, access method, namespace and database is the same identity.
        """
        identity = None if not token else key_hash(identity_key(token))
        material = "\x00".join(value or "" for value in (url, namespace, database, user, identity))
        return hashlib.sha256(material.encode()).hexdigest()

    @classmethod
    @_routed("current")
    def _replay_identity(cls) -> str:
        """The fingerprint of the identity a new connection would come back as, right now."""
        return cls._fingerprint(cls.__url, cls.__namespace, cls.__database, cls.__user, cls.__session_token)

    @classmethod
    @_routed("current")
    async def _connect_for_loop(
        cls,
        loop: asyncio.AbstractEventLoop,
        still_wanted: Callable[[], bool] | None = None,
        *,
        replacing: Any = None,
    ) -> Any:
        """Open, sign in, replay the session and cache a client for *loop*. Caller holds the lock.

        :param replacing: the client this one replaces (v0.51.0). When the open fails, it stays cached and untouched
            (nothing changed); by default, a client still cached for *loop* is dropped and retired on that failure.
            On success the new client is published in its place either way.
        """
        cls.require_connection()

        # After require_connection(), these are guaranteed to be non-None
        assert cls.__url is not None
        assert cls.__namespace is not None
        assert cls.__database is not None
        assert cls.__user is not None
        assert cls.__password is not None

        # Fingerprinted from the very settings _open_client() reads before its first await: if
        # they change while this client is being built (a signin on another loop,
        # set_connection()…), the stamp describes what the client was really built from, and no
        # longer matches the replay identity.
        replayed = cls._fingerprint(cls.__url, cls.__namespace, cls.__database, cls.__user, cls.__session_token)
        configured = cls._fingerprint(cls.__url, cls.__namespace, cls.__database, cls.__user, None)
        # The settings generation this client is built under (v0.29.0), read with the settings themselves: a
        # re-registration with other settings, or a removal, while it opens makes _publish() refuse it.
        generation = cls.__generation

        # Establish the connection
        try:
            opened = await cls._open_client(signin_as_configured=True)
        except SurrealDbConnectionError:
            stale = cls.__clients.get(loop)
            if stale is not None and stale is not replacing:
                cls.__clients.pop(loop, None)
                _cache.retire_client(stale)
                await _client.retire(stale, _DROPPED_TEXT, retryable=True)
            raise

        return await cls._replay_then_publish(
            opened,
            replayed=replayed,
            configured=configured,
            publish=lambda client, fingerprint, kind: cls._publish(loop, client, fingerprint, kind, still_wanted, generation),
        )

    @classmethod
    @_routed("current")
    async def _replay_then_publish(
        cls,
        client: Any,
        *,
        replayed: str,
        configured: str,
        publish: Callable[[Any, str, StampKind], None],
        replay: Callable[[Any], Awaitable[None]] | None = None,
    ) -> Any:
        """Replay the stored session on a freshly opened *client*, then publish it with the stamp of
        the identity it ended up with. Shared by the per-loop cache and the embedded slot.

        :param replayed: the fingerprint of the configured identity *with* the stored token.
        :param configured: the same without it — what the client is when the token is refused.
        :param publish: stamps and caches the client under the given fingerprint and stamp kind (``"stored"`` when
            the stored session was replayed, else ``"configured"``).
        :param replay: how the stored session is replayed, :meth:`_replay_session` with ``renew=True`` by default
            (a server URL); the embedded slot passes its own, which tracks its owner session and never renews.
        """
        # Deliberately after the client is opened and OUTSIDE the except of the open. A dead token
        # is not a connection failure — the socket is up, the configured credentials worked,
        # only the identity is gone — and collapsing the two would send callers debugging
        # their network. The client stays cached and usable at the configured identity, so
        # the caller can simply sign in again.
        # Published only once the replay has settled, so a rejected token still leaves a usable
        # client behind. Caching it *before* awaiting the replay would let a concurrent
        # get_client() take the fast path and run statements as the configured root user while
        # the record identity is still being established.
        try:
            # The default replay is the server URL's (the per-loop cache): the only one that renews the session.
            await (cls._replay_session(client, renew=True) if replay is None else replay(client))
        except SurrealDbConnectionError:
            # The connection itself failed during the replay: nothing is known about the client's
            # identity, and the stored session was kept for the next attempt.
            with contextlib.suppress(Exception):
                await client.close()
            raise
        except Exception:
            # Refused: the token was forgotten and the client stayed at the configured identity.
            publish(client, configured, "configured")
            raise
        except BaseException:
            # Cancelled mid-replay: nobody knows which identity the client ended up with, so it is
            # neither published nor trusted — closed, and the next caller opens a fresh one.
            with contextlib.suppress(Exception):
                await client.close()
            raise
        # A stored token makes the two fingerprints differ: the client now carries the stored session.
        publish(client, replayed, "configured" if replayed == configured else "stored")
        return client

    @classmethod
    @_routed("current")
    def _publish(
        cls,
        loop: asyncio.AbstractEventLoop,
        client: Any,
        fingerprint: str,
        kind: StampKind,
        still_wanted: Callable[[], bool] | None,
        generation: int | None = None,
    ) -> None:
        """Stamp and cache a freshly built client — unless the reconnect that asked for it was
        abandoned meanwhile (the application closed the connection, stopped the stream), or the
        connection's settings changed while it opened (v0.29.0: *generation*, the settings
        generation it was built under; the client is then closed unused and a retryable ``SurrealDbConnectionError`` raised)."""
        if still_wanted is not None and not still_wanted():
            closing = asyncio.get_running_loop().create_task(client.close())
            _BACKGROUND.add(closing)
            closing.add_done_callback(_BACKGROUND.discard)
            error = SurrealDbConnectionError("The reconnect was abandoned: its stream was torn down.")
            error.retryable = False
            raise error
        if generation is not None and generation != cls.__generation:
            # Built on settings the connection no longer serves: never cached, closed in the background, quietly
            # (a close() that raises must not end a background task with an exception nobody retrieves).
            closing = asyncio.get_running_loop().create_task(_close_quietly(client))
            _BACKGROUND.add(closing)
            closing.add_done_callback(_BACKGROUND.discard)
            error = SurrealDbConnectionError(_opening_retired_text(cls._connection_name))
            error.retryable = True
            raise error
        cls._stamp_identity(client, fingerprint=fingerprint, replayable=True, kind=kind)
        cls.__clients[loop] = client

    @classmethod
    @_routed("current")
    async def _replay_session(cls, client: Any, *, renew: bool = False) -> None:
        """Re-establish the stored identity on a freshly built connection.

        Clients are per event loop and are dropped whenever a loop dies (issue #163), so
        without this a ``reconnect()`` would silently hand back the configured root identity
        — a privilege change nobody asked for, and one that fails open rather than closed.

        With *renew* — the per-loop clients of a server URL only (v0.51.0) — a stored access token the server refuses
        is renewed with the stored refresh token (``renew_access``, SurrealDB 3.x: :meth:`_renew_on_client`,
        single-flight across event loops) and the renewed one put on *client*, which then carries the stored session.
        The embedded engine never passes it: it keeps its v0.25.0 path, with no renewal.

        A token that is still refused (no renewal, no refresh token, renewal refused or revoked) is forgotten before
        raising — by the access token the server refused, so a pair stored or rotated meanwhile stays — and the next
        call connects normally instead of failing forever on a credential the caller can no longer see.

        :raises SurrealDbConnectionError: retryable, the session kept, when the connection failed while the session
            was put back or renewed; or when another identity was stored during the renewal (the next call replays it).
        :raises SurrealDbAuthenticationError: the stored session was refused, and forgotten.
        """
        token = cls.__session_token
        if token is None:
            return
        replayed = AuthTokens(token, cls.__refresh_token)
        # See authenticate(): on HTTP the SDK stamps the token before sending, so a rejected
        # one must be rolled back or the freshly built client is born poisoned.
        previous = getattr(client, "token", None)
        try:
            await client.authenticate(token)
        except Exception as exc:
            with contextlib.suppress(Exception):
                client.token = previous
            if is_connection_failure(exc, client):
                # The network failed, not the token: keep the session for the next attempt. A
                # brief outage during a reconnect must not log the application out for good.
                raise _restore_dropped() from exc
            if not renew:
                # Forgotten only if it still is the session this replay sent: one stored meanwhile is not the refused one.
                cls._set_stored(None, expected=replayed)
                raise wrap_auth_error(exc, "restoring the session on a new connection") from exc
            outcome = await cls._renew_on_client(client, replayed, exc)
            if isinstance(outcome, str):
                return  # the client carries the renewed session: published as stored, same identity as *replayed*
            with contextlib.suppress(Exception):
                client.token = previous
            if isinstance(outcome, _client.Undecided):
                # NO_DECISION: the connection failed, the session is kept. START_OVER: another identity is stored now;
                # this client is not published as *replayed*, the next call replays what is stored then.
                raise _restore_dropped() from exc
            # Forgotten by the access token the server refused (a refused renewal already dropped the refresh token).
            refused_access, reason = outcome
            cls._forget_refused(refused_access)
            cause = reason if isinstance(reason, Exception) else exc
            raise wrap_auth_error(cause, "restoring the session on a new connection") from cause

    # ------------------------------------------------------------------
    # The embedded engine's slot (v0.25.0)
    # ------------------------------------------------------------------

    @classmethod
    @_routed("current")
    async def _acquire_embedded_client(cls) -> Any:
        """The process-wide client of the embedded engine: opened, re-selected or replaced as needed.

        :return: the client, or ``None`` when the configured URL stopped being embedded while this
            call waited for the guard (the caller then serves the configuration as it is now).
        """
        # Lock-free fast path. The slot is published URL and selection first, client last, and
        # emptied client first; reading the client again last means the URL and selection read in
        # between belong to it, even if another thread replaced the slot meanwhile.
        client = cls.__embedded_client
        if (
            client is not None
            and cls.__embedded_url == cls.__url
            and cls.__embedded_selection == (cls.__namespace, cls.__database)
            and cls.__embedded_client is client
        ):
            return client
        async with cls._embedded_guard():
            return await cls._held_embedded_client()

    @classmethod
    @_routed("current")
    async def _held_embedded_client(cls) -> Any:
        """:meth:`_acquire_embedded_client` for a caller that holds the guard: the slot's client, opened,
        re-selected or replaced as needed, or ``None`` when the configured URL is no longer embedded.

        The settings generation (v0.29.0) is read first, before any await: when ``add_connection()`` registers the
        name again with other settings, or ``remove_connection()`` removes it, while the engine opens or its session
        is selected again, the call raises a retryable ``SurrealDbConnectionError`` instead of serving the old settings
        (:meth:`_refuse_retired_embedded`).

        Issue #325: an ORM write in progress counts as having reached the database (``cache.reaching()``).
        """
        _cache.reaching()
        if not is_embedded_url(cls.__url):
            return None
        cls.require_connection()
        generation = cls.__generation
        client = cls.__embedded_client
        if client is not None and cls.__embedded_url == cls.__url:
            selection = cls.__embedded_selection
            if selection == (cls.__namespace, cls.__database):
                return client  # selected by whoever held the guard before us
            if selection is not None:
                # A real change of namespace/database, not a stale marker: the stored session
                # belongs to the previous selection, and replaying it would move the session back.
                cls.clear_session()
            try:
                await cls._reset_embedded_session(client)
            except Exception as exc:
                await cls._refuse_retired_embedded(generation, exc)
                raise
            await cls._refuse_retired_embedded(generation)
            return client
        await cls._forget_embedded()
        try:
            client = await cls._open_embedded()
        except Exception as exc:
            # Published, then raised (a refused replay): the slot holds a client on the settings read at the start.
            # A failure before publication keeps its own error, as on a server: the slot is empty, the store released.
            if cls.__embedded_client is not None:
                await cls._refuse_retired_embedded(generation, exc)
            raise
        await cls._refuse_retired_embedded(generation)
        return client

    @classmethod
    @_routed("current")
    async def _refuse_retired_embedded(cls, generation: int, cause: BaseException | None = None) -> None:
        """Raise on the embedded engine when the settings generation is no longer *generation*, the one the caller
        of :meth:`_held_embedded_client` started under. Caller holds the guard, and the slot holds the client it
        opened or selected again.

        A new URL, or a removal (no URL any more): the engine is closed and its store released
        (:meth:`_forget_embedded`). The same URL with another namespace or database: the engine is kept (a ``mem://``
        database keeps its data) and its selection marked stale, so the next call selects the current settings
        again. Either way the error is retryable, and chained to *cause* — what the open or the selection raised
        itself — when there is one.
        """
        if cls.__generation == generation:
            return
        if cls.__embedded_url != cls.__url:
            await cls._forget_embedded()
            error = SurrealDbConnectionError(_opening_retired_text(cls._connection_name))
        else:
            cls.__embedded_selection = None
            error = SurrealDbConnectionError(
                f"Connection {cls._connection_name!r} was removed or registered again with other settings while its "
                "embedded session was being selected on the old ones; the engine was kept, and the call did not run. "
                "Retry the call."
            )
        error.retryable = True
        if cause is None:
            raise error
        raise error from cause

    @classmethod
    @_routed("current")
    @contextlib.asynccontextmanager
    async def _exclusive_embedded_client(cls) -> AsyncIterator[Any]:
        """Hold the embedded engine's shared session for one identity exchange: model-level ``bind=True``, or a
        connection-level ``signin``/``signup``/``authenticate``/``invalidate`` (:meth:`_identity_client`).

        Yields the slot's client as :meth:`get_client` hands it out, with the guard held for the whole block:
        the exchange, the read-back of its record, the adoption of its token — or the restore after a failure —
        run as one step. Two exchanges on the one session would otherwise interleave, one reading back the
        record the other signed in, or storing a token the session no longer holds; so would a selection reset
        or an ``embedded_database()`` block. Yields ``None`` when the configured URL stopped being embedded while
        this call waited (the caller then serves the configuration as it is now).

        The guard is not re-entrant: inside the block, put a session back with
        :meth:`_reset_embedded_session`, never with a guarded method such as :meth:`get_client`.
        """
        async with cls._embedded_guard():
            yield await cls._held_embedded_client()

    @classmethod
    @_routed("current")
    async def _open_embedded(cls) -> Any:
        """Open the configured embedded URL, replay the stored session and publish the client in the
        slot. Caller holds the guard, and the slot is empty.

        An on-disk store is claimed for this connection first (v0.29.0): another connection of the process that has
        it open makes this raise ``SurrealDbConnectionError`` before anything opens. The claim is released when no
        client ends up in the slot.
        """
        url, namespace, database = cls.__url, cls.__namespace, cls.__database
        claimed = _claim_store(url, cls)
        # A new engine's session is the in-process owner (spec §5.7).
        cls.__embedded_owner, cls.__embedded_owner_user, cls.__embedded_owner_secret = True, False, None
        try:
            # Fingerprinted from the settings _open_client() reads before its first await, as in
            # _connect_for_loop().
            replayed = cls._fingerprint(url, namespace, database, cls.__user, cls.__session_token)
            configured = cls._fingerprint(url, namespace, database, cls.__user, None)
            client = await cls._open_client(signin_as_configured=False)

            def publish(opened: Any, fingerprint: str, kind: StampKind) -> None:
                cls._stamp_identity(opened, fingerprint=fingerprint, replayable=True, kind=kind)
                cls.__embedded_url = url
                cls.__embedded_selection = (namespace, database)
                cls.__embedded_client = opened  # last: see the fast path of _acquire_embedded_client()

            return await cls._replay_then_publish(
                client, replayed=replayed, configured=configured, publish=publish, replay=cls._replay_embedded_session
            )
        except BaseException:
            # A refused replay publishes the client, which keeps the store; any other failure leaves the slot empty.
            if cls.__embedded_client is None:
                _release_store(claimed, cls)
            raise

    @classmethod
    @_routed("current")
    async def _reset_embedded_session(cls, client: Any) -> None:
        """Re-identify the shared embedded session on the configured selection. Caller holds the guard.

        The one place that does it: back to the in-process owner (:meth:`_back_to_embedded_owner`: nothing to do when
        the session still is the owner, so no ``invalidate()``), select the
        configured namespace and database (``use()``), then replay the stored session, if any. Until
        that succeeds the slot's selection is stale, so nobody takes the fast path meanwhile and the
        next :meth:`get_client` resets again: the client is never handed out on a new selection with
        the previous identity, and nothing is closed (no ``mem://`` data lost). Model-level auth calls
        it inside :meth:`_exclusive_embedded_client` to put the stored identity back after a failed
        ``bind=True``.

        :raises SurrealDbConnectionError: the return to the owner or ``use()`` failed (never retryable), or
            the replay hit a connection failure; the selection stays stale.
        :raises SurrealDbAuthenticationError: the stored session was refused; it is forgotten, and
            the session is the owner on the configured selection.
        """
        url, namespace, database = cls.__url, cls.__namespace, cls.__database
        assert namespace is not None
        assert database is not None
        cls.__embedded_selection = None  # stale until done
        replayed = cls._fingerprint(url, namespace, database, cls.__user, cls.__session_token)
        configured = cls._fingerprint(url, namespace, database, cls.__user, None)
        await cls._back_to_embedded_owner(client)
        try:
            await client.use(namespace, database)
        except Exception as exc:
            error = SurrealDbConnectionError(
                f"Can't select namespace {namespace!r} and database {database!r} on the embedded database {url!r}: {exc}"
            )
            error.retryable = False
            raise error from exc
        try:
            await cls._replay_embedded_session(client)
        except SurrealDbConnectionError:
            raise  # the selection stays stale
        except Exception:
            # Refused: the token is forgotten and the session is the owner on the selection — as at open.
            cls._stamp_identity(client, fingerprint=configured, replayable=True, kind="configured")
            cls.__embedded_selection = (namespace, database)
            raise
        kind: StampKind = "configured" if replayed == configured else "stored"
        cls._stamp_identity(client, fingerprint=replayed, replayable=True, kind=kind)
        cls.__embedded_selection = (namespace, database)

    @classmethod
    @_routed("current")
    async def _replay_embedded_session(cls, client: Any) -> None:
        """:meth:`_replay_session` on the embedded slot's session, as an identity exchange
        (:meth:`_embedded_exchange`) when a session is stored. Caller holds the guard."""
        if cls.__session_token is None:
            await cls._replay_session(client)  # nothing to replay: no exchange
            return
        await cls._embedded_exchange(client, lambda: cls._replay_session(client, renew=False))

    @classmethod
    @_routed("current")
    async def _embedded_exchange(cls, client: Any, exchange: Callable[[], Awaitable[_R]]) -> _R:
        """Run one identity exchange (``signin``, ``signup``, ``authenticate``, a replayed token) on the embedded
        slot's shared session, tracking whether that session is still the in-process owner (spec §5.7, D17).
        Caller holds the guard.

        While the session is the owner of an **in-memory** engine (``mem://``, ``memory``), the temporary owner user
        is defined first — the only way back to the owner afterwards (:meth:`_back_to_embedded_owner`). That
        definition failing (a user of that name exists, or the engine refused it) raises before *exchange* runs. If
        the exchange then fails, the session is unchanged — still the owner — and the user is removed at once. Once it
        succeeded, the session is no longer the owner. File-backed engines define no user (they are reopened).

        :raises SurrealDbConnectionError: the owner user could not be defined (fixed text, not retryable).
        """
        owner = cls.__embedded_owner
        if owner and is_memory_url(cls._embedded_slot_url()):
            await cls._define_embedded_owner_user(client)
        try:
            result = await exchange()
        except BaseException:
            if owner:
                # The session is unchanged (SDK 3.0, M28): still the owner, so the user is not needed.
                await cls._remove_embedded_owner_user(client, quiet=True)
            raise
        cls.__embedded_owner = False
        return result

    @classmethod
    @_routed("current")
    def _embedded_slot_url(cls) -> str | None:
        """The URL of the engine in the slot, else (while it opens) the configured one."""
        return cls.__embedded_url if cls.__embedded_client is not None else cls.__url

    @classmethod
    @_routed("current")
    async def _define_embedded_owner_user(cls, client: Any) -> None:
        """Define the temporary owner user of an in-memory engine (spec §5.7, M28-b), unless this slot still has one.
        Caller holds the guard; the session is the owner.

        The plain statement, never ``OVERWRITE`` or ``IF NOT EXISTS``: a user of that name the application defined is
        refused, never replaced or later removed. The password is a literal (the engine takes no parameter there): a
        fresh ``secrets.token_urlsafe(32)``, checked against its shape before it is inlined, kept in the slot only.

        :raises SurrealDbConnectionError: the engine refused the statement — a fixed text, with neither ``__cause__``
            nor ``__context__``: an engine error may quote the statement, so the secret.
        """
        if cls.__embedded_owner_user:
            return
        secret = secrets.token_urlsafe(32)
        failed = not _OWNER_SECRET.fullmatch(secret)
        if not failed:
            try:
                await _client.query(
                    client,
                    f"DEFINE USER {_OWNER_USER} ON ROOT PASSWORD '{secret}' ROLES OWNER DURATION FOR SESSION NONE",
                )
            except Exception:  # not bound: the fixed error below must not carry it as its context
                failed = True
        if failed:
            raise _owner_error(_OWNER_DEFINE_FAILED) from None
        cls.__embedded_owner_secret = secret
        cls.__embedded_owner_user = True

    @classmethod
    @_routed("current")
    async def _remove_embedded_owner_user(cls, client: Any, *, quiet: bool = False) -> None:
        """Remove the temporary owner user this slot defined, if it has one; the session is the owner. Caller holds
        the guard. A user this slot did not define is never removed.

        :param quiet: a failure is not raised; the user is kept as this slot's, and removed by the next return to the
            owner (:meth:`_back_to_embedded_owner`).
        :raises SurrealDbConnectionError: the removal failed (fixed text, no ``__cause__``/``__context__``).
        """
        if not cls.__embedded_owner_user:
            return
        failed = False
        try:
            await _client.query(client, f"REMOVE USER {_OWNER_USER} ON ROOT")
        except Exception:  # not bound: see _define_embedded_owner_user()
            failed = True
        if failed:
            if quiet:
                return
            raise _owner_error(_OWNER_REMOVE_FAILED) from None
        cls.__embedded_owner_user = False
        cls.__embedded_owner_secret = None

    @classmethod
    @_routed("current")
    async def _back_to_embedded_owner(cls, client: Any, *, ended: Callable[[], None] | None = None) -> None:
        """Return the embedded slot's shared session to the in-process owner (spec §5.7, D17). Caller holds the guard.

        - Still the owner (no exchange succeeded since the engine opened, or since the last return): nothing is sent —
          no ``invalidate()``, which SDK 3.0 turns into an anonymous, denied session — except the removal of an owner
          user a previous return could not remove.
        - An in-memory engine (``mem://``, ``memory``): ``invalidate()``, ``signin`` as the temporary owner user,
          then its removal. Its data stays (closing would lose it).
        - A file-backed engine: ``close()`` then ``connect()`` on the same client: the engine reopens its store, data
          kept, as the owner.

        :param ended: called once the previous identity has ended (``invalidate()`` or ``close()`` succeeded).
        :raises SurrealDbConnectionError: a step failed (not retryable). The session is then never left anonymous
            silently: the slot still says it is not the owner, so the next reset runs the same path again.
        """
        if cls.__embedded_owner:
            await cls._remove_embedded_owner_user(client, quiet=True)
            return
        if not is_memory_url(cls._embedded_slot_url()):
            try:
                await client.close()
                if ended is not None:
                    ended()
                await client.connect()
            except Exception as exc:
                error = SurrealDbConnectionError(
                    f"Can't reopen the embedded database {cls._embedded_slot_url()!r} to return to its owner session: {exc}"
                )
                error.retryable = False
                raise error from exc
            cls.__embedded_owner = True
            return
        try:
            await client.invalidate()
        except Exception as exc:
            error = SurrealDbConnectionError(
                f"Can't end the session of the embedded database {cls._embedded_slot_url()!r} to return to its owner "
                f"session: {exc}"
            )
            error.retryable = False
            raise error from exc
        if ended is not None:
            ended()
        secret = cls.__embedded_owner_secret
        failed = secret is None or not cls.__embedded_owner_user
        if not failed:
            credentials = _encoding.encode({"username": _OWNER_USER, "password": secret})
            try:
                await client.signin(credentials)
            except Exception:  # not bound: an error of the sign-in may quote the secret
                failed = True
        if failed:
            raise _owner_error(_OWNER_SIGNIN_FAILED) from None
        cls.__embedded_owner = True
        await cls._remove_embedded_owner_user(client)

    @classmethod
    @_routed("current")
    @contextlib.asynccontextmanager
    async def _embedded_guard(cls) -> AsyncIterator[None]:
        """Hold the embedded slot's lock.

        A ``threading.Lock``, because the slot is shared by every loop and thread, acquired
        **cooperatively** — without blocking, retried after a short sleep — so a second coroutine
        on the same loop waits without freezing the loop (a blocking acquire would deadlock it).
        Not re-entrant: no guarded section calls another guarded method.
        """
        lock = cls.__embedded_lock
        while not lock.acquire(blocking=False):
            await asyncio.sleep(0.001)
        try:
            yield
        finally:
            lock.release()

    @classmethod
    @_routed("current")
    async def _forget_embedded(cls) -> None:
        """Close the embedded slot's client and empty the slot. Caller holds the guard.

        A no-op when the slot is empty, so a close with no engine open changes nothing it did not
        change before (the stored-function signature cache in particular). Otherwise the slot is
        emptied first — nobody is handed the client while it closes — and the signature cache is
        cleared: a new ``mem://`` database may define the same function name differently. The client's on-disk store,
        if any, is released for another connection (v0.29.0).
        """
        client = cls.__embedded_client
        if client is None:
            return
        key = store_key(cls.__embedded_url)
        cls.__embedded_client = None
        cls.__embedded_url = None
        cls.__embedded_selection = None
        # Closed: whatever was signed in, and an in-memory engine's owner user, end with it.
        cls.__embedded_owner, cls.__embedded_owner_user, cls.__embedded_owner_secret = True, False, None
        _cache.retire_client(client)
        try:
            with contextlib.suppress(Exception):
                await client.close()
        finally:
            _release_store(key, cls)
        cls.clear_function_signature_cache()

    @classmethod
    @_routed("current")
    async def _close_embedded(cls) -> None:
        """Close the embedded engine's client, if the slot holds one (from any loop or thread)."""
        if cls.__embedded_client is None:
            return
        async with cls._embedded_guard():
            await cls._forget_embedded()

    @classmethod
    @_routed("current")
    async def _enter_embedded_block(cls, url: str, namespace: str, database: str) -> _ManagerState:
        """Point the manager at an isolated embedded database for ``embedded_database()``; return what to put back.

        One guarded step: snapshot the settings, the stored session, the lost-identity loops and the embedded
        slot; empty the slot **without closing** its client (an outer engine and its data come back after the
        block); then :meth:`set_connection` (which forgets the stored session, the lost-identity loops and the
        stored-function signatures for the block). Doing the detach and the re-point under the guard at once
        means a concurrent first :meth:`get_client` on another thread either completes before the block — its
        client is detached with the rest — or waits and then opens the block's engine: it can never publish an
        engine for the outer settings into the block's slot. Per-loop server clients are neither closed nor used,
        even by a :meth:`close_connection` or :meth:`reconnect` inside the block (they close the engine only). An
        outer engine on the block's own on-disk store is closed for the block (SDK 3.0's engine locks its store;
        the data stays on disk), and connected again by :meth:`_exit_embedded_block`.

        Private, for :mod:`surreal_orm_lite.testing`; the caller validates the URL, namespace and database.
        """
        async with cls._embedded_guard():
            state = _ManagerState(
                url=cls.__url,
                user=cls.__user,
                password=cls.__password,
                namespace=cls.__namespace,
                database=cls.__database,
                session_token=cls.__session_token,
                refresh_token=cls.__refresh_token,
                lost_identity=tuple(cls.__lost_identity),
                embedded_client=cls.__embedded_client,
                embedded_url=cls.__embedded_url,
                embedded_selection=cls.__embedded_selection,
                embedded_owner=cls.__embedded_owner,
                embedded_owner_user=cls.__embedded_owner_user,
                embedded_owner_secret=cls.__embedded_owner_secret,
                reconnect=cls.__reconnect,
                renew_access=cls.__renew_access,
            )
            outer, outer_key = cls.__embedded_client, store_key(cls.__embedded_url)
            cls.__embedded_client = None  # first: see the fast path of _acquire_embedded_client()
            cls.__embedded_url = None
            cls.__embedded_selection = None
            cls.__embedded_owner, cls.__embedded_owner_user, cls.__embedded_owner_secret = True, False, None
            if outer is not None and outer_key is not None and outer_key == store_key(url):
                # SDK 3.0's engine locks its store: the block cannot open the store the outer engine has open. The
                # outer engine is closed for the block (its data stays on disk) and connected again after it.
                with contextlib.suppress(Exception):
                    await outer.close()
                state = dataclasses.replace(state, embedded_closed=True)
            cls.set_connection(url=url, namespace=namespace, database=database)
        return state

    @classmethod
    @_routed("current")
    async def _exit_embedded_block(cls, state: _ManagerState) -> None:
        """Close the block's engine and put back everything :meth:`_enter_embedded_block` snapshotted.

        One guarded step. The event loops that were in the lost-identity state before the block are put back in
        it (unless closed since): the block's :meth:`set_connection` must not silently lift that guard. The
        stored-function signatures are forgotten (the block's belong to its discarded database). Everything is
        restored before the block's client is closed, so even an interrupted close leaves the previous state in
        place. An outer engine closed for the block because it has the block's store open (SDK 3.0's engine locks its
        store) is connected again once the block's engine is closed: back to the owner, its selection stale, so the
        next call selects and replays the stored session; if it cannot be reopened, the slot is left empty and the
        next call opens the store again.

        Store claims (v0.29.0): the block's on-disk store is released, unless it is the restored engine's — that
        engine, detached for the block, still has it open, and holds it again even if a close inside the block
        released it.
        """
        async with cls._embedded_guard():
            block_client = cls.__embedded_client  # whatever the block left in the slot
            block_key = store_key(cls.__embedded_url)
            cls.__url = state.url
            cls.__user = state.user
            cls.__password = state.password
            cls.__namespace = state.namespace
            cls.__database = state.database
            cls.__reconnect = state.reconnect
            cls.__renew_access = state.renew_access
            cls._bump_settings_epoch()
            restored = None if state.session_token is None else AuthTokens(state.session_token, state.refresh_token)
            cls._set_stored(restored)
            cls.__lost_identity.clear()
            for loop in state.lost_identity:
                if not loop.is_closed():
                    cls.__lost_identity.add(loop)
            restored = state.embedded_client
            if state.embedded_closed and restored is not None:
                # Closed for the block (same store): the block's engine releases the store's lock first, then the
                # outer engine reopens it as the owner, its selection stale so that the next call selects and replays.
                if block_client is not None and block_client is not restored:
                    _cache.retire_client(block_client)
                    with contextlib.suppress(Exception):
                        await block_client.close()
                    block_client = None
                try:
                    await restored.connect()
                except Exception:
                    restored = None  # nothing to come back to: the next call opens the store again
                state = dataclasses.replace(
                    state, embedded_selection=None, embedded_owner=True, embedded_owner_user=False, embedded_owner_secret=None
                )
            cls.__embedded_url = state.embedded_url if restored is not None else None
            cls.__embedded_selection = state.embedded_selection
            cls.__embedded_owner = state.embedded_owner
            cls.__embedded_owner_user = state.embedded_owner_user
            cls.__embedded_owner_secret = state.embedded_owner_secret
            cls.__embedded_client = restored  # last: see the fast path of _acquire_embedded_client()
            cls.clear_function_signature_cache()
            restored_key = None if restored is None else store_key(state.embedded_url)
            _reclaim_store(restored_key, cls)
            if restored is None and state.embedded_client is not None:
                _cache.retire_client(state.embedded_client)
                _release_store(store_key(state.embedded_url), cls)
            if block_client is not None and block_client is not state.embedded_client:
                _cache.retire_client(block_client)
                try:
                    with contextlib.suppress(Exception):
                        await block_client.close()
                finally:
                    if block_key != restored_key:
                        _release_store(block_key, cls)

    @classmethod
    @_routed("current", unknown_name="ignore")
    async def close_connection(cls, name: str | None = None) -> None:
        """
        Close this event loop's connection to the SurrealDB instance.

        With *name* (v0.29.0), that registered connection's; without it, the current connection's (the innermost
        ``using()`` block's, else the default one) — never every connection: :meth:`close_all_connections` does
        that. A name that is not registered closes nothing and raises nothing (after its type check), and neither
        does a call inside a ``using()`` block whose connection was removed meanwhile.
        *name* is accepted in code and by type checkers but hidden from ``inspect.signature()``, so a framework that
        fills parameters from a request (FastAPI ``Depends(SurrealDBConnectionManager.get_client)``) never lets request
        data choose the connection, as in v0.28.

        Only the running loop's client is closed: another loop may still be using its own,
        and closing that one from here is both impossible and wrong. Use
        :meth:`close_all_connections` to tear everything down.

        The embedded engine's client — one for the whole process (:meth:`get_client`) — is closed
        too, from whichever loop or thread calls this: a ``mem://`` database is discarded with it
        and the next call opens a new, empty one; a file-backed one (``surrealkv://``, ``file://``)
        reopens with its data. A client obtained before the close is closed with it (SDK 3.0 shuts the
        engine down): do not use it afterwards.

        While an embedded URL is configured, **only the engine** is closed: the running loop's
        server client, its live queries and its identity (even one set with ``store=False``) are
        left as they are, for when a server URL is configured back (so :meth:`is_connected` stays
        true on a loop that keeps one), and so is a lost-identity state of the loop's server
        connection. :meth:`close_all_connections` and :meth:`unset_connection` close the server
        clients too, and end that state.

        :raises TypeError: *name* is not a ``str``.
        :raises ValueError: *name* is empty.
        """
        if cls.is_embedded():
            # Server clients are untouched while an embedded URL is configured: closing the engine says
            # nothing about the server connection, its live readers or the identity it should come back as.
            await cls._close_embedded()
            return
        cls.__prune_dead_loops()
        # Before the socket goes: a live-query reader is parked on a queue nothing will ever
        # feed once the connection is gone, so releasing them has to happen here — this
        # connection's readers only: another connection's ride a client this close leaves open.
        close_all_subscribers(owner=cls._connection_name)
        # Closing is an explicit choice: the next connection is the configured identity.
        cls._identity_restored()
        await cls._close_embedded()
        client = cls.__clients.pop(asyncio.get_running_loop(), None)
        if client is None:
            return
        _cache.retire_client(client)
        await _client.retire(client, _closed_text("close_connection()"))

    @classmethod
    @_routed("every")
    async def close_all_connections(cls) -> None:
        """
        Close every cached connection, whatever loop created it.

        Every client is retired: a reference to one kept by the application refuses its next request. The running
        loop's client is closed here; another live loop's is closed on that loop, in the background.

        The embedded engine's client is closed too, as by :meth:`close_connection` (a ``mem://``
        database is discarded with it).
        """
        loop = asyncio.get_running_loop()
        # Every loop's client is dropped below, so every loop's readers of this connection are
        # released too — another loop's through its own thread, since only that loop may wake its queues.
        close_all_subscribers(owner=cls._connection_name, every_loop=True)
        cls.__lost_identity.clear()
        await cls._close_embedded()
        reason = _closed_text("close_all_connections()")
        client = cls.__clients.pop(loop, None)
        if client is not None:
            _cache.retire_client(client)
            await _client.retire(client, reason)
        for other_loop, other in list(cls.__clients.items()):
            _cache.retire_client(other)
            _client.refuse(other, reason)
            if not other_loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    other_loop.call_soon_threadsafe(_spawn_retire, other, reason)
        cls.__clients.clear()

    @classmethod
    @_routed("current")
    @contextlib.asynccontextmanager
    async def ephemeral_client(cls) -> AsyncIterator[Any]:
        """A short-lived, **anonymous** client on the configured URL/namespace/database.

        Unlike :meth:`get_client`, this never enters the per-event-loop cache and never signs
        in as the configured user — it is handed to the caller anonymous, ready to be
        authenticated as somebody else. That is what lets model-level auth (v0.17.0) sign a
        record user in without re-identifying the connection every other model shares.

        Closed on exit, including when the body raises. Closing is best-effort: a connection
        the server already dropped must not turn into an error the caller never caused.

        Not available on the embedded engine (``mem://``, ``surrealkv://<path>`` …): every
        in-process client is a database of its own, so a second one could not see the configured
        database. Refused before anything is opened; use :meth:`get_client`.

        :raises ValueError: if no connection has been configured.
        :raises SurrealDbConnectionError: if the configured URL is one the installed SDK refuses, or the
            connection cannot be opened.
        :raises SurrealDbError: if the configured URL addresses the embedded engine.
        """
        cls.require_connection()
        if cls.is_embedded():
            raise SurrealDbError(ephemeral_unsupported(cls.__url))
        client = await cls._open_client(signin_as_configured=False)
        try:
            yield client
        finally:
            await _client.retire(client, _EPHEMERAL_CLOSED_TEXT)

    @classmethod
    @_routed("current")
    @contextlib.asynccontextmanager
    async def transaction(cls, name: str | None = None) -> Any:
        """Atomic transaction. Strategy depends on server capability:

        - WebSocket + SurrealDB 3.x or 4.x (native ``begin()`` available, ``Features.TRANSACTIONS``) →
          ``InteractiveTransaction``: operations run immediately inside the server-side
          transaction (tagged by ``txn_id``); reads inside the transaction see
          uncommitted writes.
        - HTTP, the embedded engine, or WebSocket on SurrealDB 2.x (native ``begin()`` absent)
          → ``BufferedTransaction``: writes are buffered and flushed as one BEGIN…COMMIT at
          commit (v0.8.0); reads inside the transaction raise.

        Exception semantics: an exception in the body triggers ``cancel()`` and re-raises
        (rollback). A server-side rollback surfaces as ``SurrealDbError`` from
        ``commit()`` BEFORE deferred ``post_*`` signals fire. An exception from a deferred
        handler surfaces AFTER a durable commit (not a rollback).

        A failed statement fails the transaction on every strategy (issue #268): after a statement
        fails inside the block — even when the block catches its error and carries on — the
        transaction is cancelled when the block ends, nothing is committed, and leaving the block
        raises ``SurrealDbError`` (``SurrealDbConflictError`` for a retryable conflict, so
        ``retry_on_conflict`` still retries). A buffered batch fails as a whole at commit; an
        interactive transaction raises "The transaction was cancelled: a statement in it failed;
        nothing was committed (SurrealDbError)", which names the type of the failed statement's
        error and is chained to it. When the body's own exception propagates, that exception wins.
        A read the ORM answers itself (a missing table read as no rows, ``get()`` raising
        ``SurrealDbNotFoundError``) is not a failed statement.

        A query the server refuses as a whole (a statement it cannot parse) raises ``SurrealDbError``
        with the server's reason and the position, without the server's excerpt of the statement
        (issue #278): "Transaction failed: the server refused statement 2 of 3: … (at line 1, column 7
        of the statement)" at a buffered commit, the embedded engine included.

        A dropped WebSocket (v0.51.0): the server rolls an interactive transaction back with its connection. Once the
        connection came back, every further operation of the transaction raises ``SurrealDbConnectionError``
        (``retryable=True``, ``may_have_run=False``) before anything is sent, and leaving the block commits nothing
        and sends no cancel: run the whole block again. A commit caught by the drop raises it with
        ``may_have_run=True`` (it may have committed). A buffered transaction sends nothing before its commit, which
        runs on the reconnected connection.

        SurrealDB has no savepoints/nested transactions; nested ``transaction()`` calls
        open INDEPENDENT transactions, not savepoints.

        With *name* (v0.29.0), the transaction runs on that registered connection; without it, on the current
        connection (the innermost ``using()`` block's, else the default one), resolved when this is called. A
        transaction is one connection's, one database's. When that connection is removed, or registered again
        with other settings, while the block is open, the transaction is cancelled when the block ends and nothing
        is committed: the exit raises ``SurrealDbConnectionError`` (open it again) — or, when the body raised, its
        own exception propagates unchanged with that explanation added as a note (PEP 678). A model routed to another
        connection refuses to join the transaction: its write, ``objects(tx=)``, ``refresh(tx=)`` or
        ``call_function(tx=)`` raises ``SurrealDbError`` before anything is sent.
        *name* is accepted in code and by type checkers but hidden from ``inspect.signature()``, so a framework that
        fills parameters from a request (FastAPI ``Depends(SurrealDBConnectionManager.get_client)``) never lets request
        data choose the connection, as in v0.28.

        Example::

            async with SurrealDBConnectionManager.transaction() as tx:
                users = await User.objects(tx=tx).filter(status="active").exec()
                await User.objects(tx=tx).filter(role="guest").bulk_update(role="member")

        :raises TypeError: *name* is not a ``str``.
        :raises ValueError: *name* is empty or not a registered connection.
        """
        # Read before get_client(): any change from this point on — while the client opens, is selected again or
        # begins — ends the block: get_client() raises the retryable error, or the exit cancels and raises.
        generation = cls.__generation
        client = await cls.get_client()
        url = cls.__url or ""
        tx: Transaction
        if url.startswith(("ws://", "wss://")) and client.is_feature_supported(Features.TRANSACTIONS):
            try:
                txn_id = await client.begin()
            except (UnsupportedFeatureError, NotFoundError):
                txn_id = None
            tx = InteractiveTransaction(client, txn_id) if txn_id is not None else BufferedTransaction(client)
        else:
            tx = BufferedTransaction(client)
        tx._connection_name = cls._connection_name
        tx._connection_generation = generation
        if isinstance(tx, InteractiveTransaction):
            # Open on its client until the block ends: a client the manager replaces is closed after it (v0.51.0).
            _client.open_transaction(client, tx)

        try:
            yield tx
        except Exception as exc:
            await tx.cancel()
            if cls.__generation != tx._connection_generation:
                # The body's own exception propagates, the same object: the note says why nothing was committed,
                # once even when a nested block of this connection was open across the change too.
                note = _transaction_retired_text(cls._connection_name)
                if note not in getattr(exc, "__notes__", []):
                    exc.add_note(note)
            raise
        else:
            if cls.__generation != tx._connection_generation:
                # The connection was removed or registered again with other settings while the block was open: never
                # commit into the old database. No deferred post_* signal, no cache invalidation (cancel() forgets).
                await tx.cancel()
                error = SurrealDbConnectionError(_transaction_retired_text(cls._connection_name))
                error.retryable = False
                raise error
            # A commit failure (e.g. a server-side conflict surfacing at COMMIT) must also
            # cancel: on the interactive strategy the txn rides the shared connection, so we
            # never leave it half-open. cancel() is best-effort/idempotent on both strategies.
            try:
                await tx.commit()
            except Exception:
                await tx.cancel()
                raise
            _client.close_transaction(client, tx)  # ended: the post_* handlers run after it
            await tx.fire_post_commit()
        finally:
            _client.close_transaction(client, tx)

    # ------------------------------------------------------------------
    # Authentication (v0.16.0)
    # ------------------------------------------------------------------

    @classmethod
    @_routed("current")
    @contextlib.asynccontextmanager
    async def _identity_client(cls) -> AsyncIterator[tuple[Any, bool]]:
        """The client whose identity :meth:`signin`, :meth:`signup`, :meth:`authenticate` or :meth:`invalidate`
        sets, and whether it is the embedded engine's shared session.

        On a server URL, this event loop's client; a lost-identity state does not block it, since the caller is
        setting the identity. On an embedded URL, the engine's one session, **held** for the whole block
        (:meth:`_exclusive_embedded_client`): the SDK exchange and the adoption of its token — for
        ``invalidate``, the return to the owner and the re-selection — run as one step. A model-level ``bind=True``
        exchange holds the same session from its sign-in to the adoption of its token, so neither can land in the
        middle of the other: without that, the exchange would read back the record signed in here, or store a
        token the session no longer holds. When the URL was re-pointed at a server while this call waited, that
        server is served, as :meth:`get_client` does.

        The guard is not re-entrant: inside the block, call no guarded method (:meth:`get_client`,
        :meth:`close_connection` …).
        """
        while is_embedded_url(cls.__url):
            async with cls._exclusive_embedded_client() as shared:
                if shared is not None:
                    yield shared, True
                    return
        yield await cls._acquire_client(restoring_identity=True), False

    @classmethod
    @_routed("current")
    async def signin(
        cls,
        *,
        username: str | None = None,
        password: str | None = None,
        access: str | None = None,
        variables: Mapping[str, Any] | None = None,
        refresh: str | None = None,
        namespace: str | None = None,
        database: str | None = None,
        store: bool = True,
    ) -> AuthTokens:
        """Authenticate the connection, and remember the identity for later reconnects.

        Exactly one of three credential shapes::

            # a record user, against a DEFINE ACCESS … TYPE RECORD method
            await SurrealDBConnectionManager.signin(
                access="account", variables={"email": email, "pass": password},
            )

            # a system user (root, or namespace/database level)
            await SurrealDBConnectionManager.signin(username="root", password="root")

            # renew an existing record session — SurrealDB 3.x only
            await SurrealDBConnectionManager.signin(access="account", refresh=stored_refresh)

        ``namespace``/``database`` default to the configured connection's **for record
        access**, which the server requires. A system user gets neither unless you pass them:
        a root user is defined at no level, and sending them would turn a root signin into a
        database-user signin against a user that does not exist.

        .. warning::
            **This changes the identity of the whole connection.** The manager caches one
            client per event loop and every model shares it, so every subsequent ORM
            operation runs as the identity signed in here — not just the caller's. An
            application serving concurrent users must not route them through a single
            connection manager identity. On the embedded engine (``mem://``,
            ``surrealkv://<path>`` …) it is the identity of the whole process — every event
            loop and thread — since one in-process client serves them all. There, the call
            holds that session from the sign-in to the adoption of the token, so it runs
            one at a time with model-level ``bind=True`` calls and the other connection-level
            identity methods: the last one wins, and the stored token is the session's.

        .. warning::
            **Refresh tokens rotate.** A successful ``refresh=`` exchange kills the token it
            spent, immediately and permanently. Persist ``tokens.refresh`` before the next
            request: dropping it logs the user out for good, with no error raised at the call
            site to warn you.

        On a server URL (v0.51.0), the credentials are exchanged on a short-lived connection of
        their own (one more connection per call), then this event loop's shared connection is
        authenticated with the access token only: the refresh token is returned (and stored with
        *store*), never held by a shared connection. When the exchange succeeded but the shared
        connection could not be authenticated, the error raised carries the tokens obtained on
        ``error.tokens``; nothing is stored and the connection's identity is unchanged.

        :param store: whether the resulting token becomes the identity replayed on reconnect.
            Pass ``False`` to mint a token for someone else — issuing a JWT for a web client —
            without changing what this process re-authenticates as. The connection's *current*
            session changes either way; that is the SDK's behaviour and the ORM does not hide it.
        :return: the access token, plus the refresh token on SurrealDB 3.x when the access
            method declares ``WITH REFRESH`` (always ``None`` on 2.6.x).
        :raises ValueError: for an invalid credential combination — raised **before** any
            request is issued.
        :raises SurrealDbAuthenticationError: if the server refuses the credentials, or (with
            ``error.tokens`` set) the new access token on the shared connection.
        :raises SurrealDbConnectionError: if a connection cannot be opened or fails; with
            ``error.tokens`` set when the exchange had succeeded.
        """
        payload = _encoding.encode(
            build_auth_payload(
                username=username,
                password=password,
                access=access,
                variables=variables,
                refresh=refresh,
                namespace=namespace,
                database=database,
                default_namespace=cls.__namespace,
                default_database=cls.__database,
            )
        )
        async with cls._identity_client() as (client, embedded):
            if not embedded:
                return await cls._signin_exchange(
                    client, "signin", lambda short_lived_client: short_lived_client.signin(payload), store=store
                )

            async def exchange() -> Any:
                try:
                    return await client.signin(payload)
                except Exception as exc:
                    raise wrap_auth_error(exc, "signin") from exc

            tokens = await cls._embedded_exchange(client, exchange)
            return cls._adopt_tokens(tokens, store=store, operation="signin", client=client, embedded=True)

    @classmethod
    @_cache.invalidates("all")
    @_routed("current")
    async def signup(
        cls,
        *,
        access: str | None = None,
        variables: Mapping[str, Any] | None = None,
        namespace: str | None = None,
        database: str | None = None,
        store: bool = True,
    ) -> AuthTokens:
        """Register a new record user through a ``DEFINE ACCESS … TYPE RECORD`` SIGNUP clause.

        ::

            tokens = await SurrealDBConnectionManager.signup(
                access="account", variables={"email": email, "pass": password},
            )

        Only record access is accepted — SurrealDB has no signup for system users. On success
        the connection is left authenticated as the newly created record, exactly as
        :meth:`signin` leaves it; the warnings there apply here too — on the embedded engine,
        for the whole process (every event loop and thread).

        ``access`` and ``variables`` are declared optional in the signature so that omitting one
        raises a :class:`ValueError` explaining what is missing, rather than a bare
        ``TypeError``. Both are required in practice.

        On a server URL (v0.51.0), the signup runs on a short-lived connection as :meth:`signin`
        does. When the shared connection could not be authenticated afterwards, the record exists
        and the error carries its tokens on ``error.tokens``: resume with
        ``authenticate(error.tokens.access)``, not with another ``signup()``.

        :raises ValueError: if ``access`` or ``variables`` is missing — before any request.
        :raises SurrealDbAuthenticationError: if the server refuses the signup, or (with
            ``error.tokens`` set) the new access token on the shared connection.
        :raises SurrealDbConnectionError: if a connection cannot be opened or fails; with
            ``error.tokens`` set when the signup had succeeded.
        """
        payload = _encoding.encode(
            build_auth_payload(
                access=access,
                variables=variables,
                namespace=namespace,
                database=database,
                default_namespace=cls.__namespace,
                default_database=cls.__database,
            )
        )
        async with cls._identity_client() as (client, embedded):
            if not embedded:
                return await cls._signin_exchange(
                    client, "signup", lambda short_lived_client: short_lived_client.signup(payload), store=store
                )

            async def exchange() -> Any:
                try:
                    return await client.signup(payload)
                except Exception as exc:
                    raise wrap_auth_error(exc, "signup") from exc

            tokens = await cls._embedded_exchange(client, exchange)
            return cls._adopt_tokens(tokens, store=store, operation="signup", client=client, embedded=True)

    @classmethod
    @_routed("current")
    async def _signin_exchange(
        cls, client: Any, operation: str, exchange: Callable[[Any], Awaitable[Any]], *, store: bool
    ) -> AuthTokens:
        """The server path of :meth:`signin` and :meth:`signup` (v0.51.0): exchange the credentials on a short-lived
        anonymous client of the same URL (:meth:`ephemeral_client`) with *exchange* (the SDK call, given that client),
        then put the identity on *client*, this loop's shared client, with its access token only.

        So no client the manager shares ever holds a refresh token: the refresh token goes back to the caller (and to
        the stored session with *store*), never to the shared client, which therefore never renews or spends it.

        When the exchange succeeded but *client* could not take the access token, the error carries the tokens
        obtained (``error.tokens``), nothing is stored and *client*'s identity is unchanged (:func:`_not_adopted`).

        :raises SurrealDbConnectionError: the short-lived client could not be opened (``tokens`` is ``None``), or
            *client*'s connection failed after the exchange (``tokens`` set).
        :raises SurrealDbAuthenticationError: the server refused the credentials (``tokens`` is ``None``), or
            refused the new access token on *client* (``tokens`` set).
        """
        async with cls.ephemeral_client() as short_lived_client:
            try:
                answer = await exchange(short_lived_client)
            except Exception as exc:
                raise wrap_auth_error(exc, operation) from exc
        tokens = cls._tokens_of(answer, operation)
        try:
            await client.authenticate(tokens.access)
        except Exception as exc:
            raise _not_adopted(exc, client, operation, tokens) from exc
        return cls._adopt_tokens(tokens, store=store, operation=operation, client=client, embedded=False)

    @staticmethod
    def _tokens_of(tokens: Any, operation: str) -> AuthTokens:
        """The SDK's ``Tokens`` as :class:`AuthTokens`.

        The SDK types ``access`` as optional; the ORM does not hand back a token-shaped object with no token in it, so
        an empty one is an authentication failure rather than a surprise ``None`` three call frames later.
        """
        access = getattr(tokens, "access", None)
        if not access:
            raise SurrealDbAuthenticationError(f"The server returned no access token for {operation}.")
        return AuthTokens(access=access, refresh=getattr(tokens, "refresh", None))

    @classmethod
    @_routed("current")
    def _adopt_tokens(cls, tokens: Any, *, store: bool, operation: str, client: Any, embedded: bool) -> AuthTokens:
        """Record *tokens* (the SDK's ``Tokens`` or :class:`AuthTokens`) as *client*'s identity, optionally
        remembering them as the stored session (:meth:`_tokens_of` refuses an empty access token).

        :param embedded: whether *client* is the embedded engine's shared session. An identity set
            there leaves this loop's lost-identity state as it is (:meth:`_identity_restored` is a
            server matter), as :meth:`close_connection` on an embedded URL does.
        """
        adopted = cls._tokens_of(tokens, operation)
        if store:
            cls._set_stored(adopted)
        cls._stamp_identity(client, replayable=store, kind="stored" if store else "unstored", access=adopted.access)
        if not embedded:
            cls._identity_restored()
        return adopted

    @classmethod
    @_routed("current")
    def _stamp_identity(
        cls,
        client: Any,
        *,
        replayable: bool,
        fingerprint: str | None = None,
        kind: StampKind | None = None,
        access: str | None = None,
    ) -> None:
        """Record that the manager just set *client*'s identity, and whether a reconnect restores it,
        and mint the client's query-cache scope: a new one at every stamp, so cached results never
        cross identities; the scope is retired when the manager drops the client.

        *fingerprint* is what the client was built from when that was read before an await; by
        default, the current replay identity. *kind* is what the manager put on the client
        (:data:`~.resilience.StampKind`); by default ``"unstored"`` when not *replayable*, else
        ``"stored"`` when a session is stored and ``"configured"`` when none is. The stamp is an
        :class:`~.resilience.IdentityStamp` with a new serial.

        A shared server client's state (``_client.note_identity``, v0.51.0) records the stamp and the identity the
        server must confirm for it: the configured user's name for ``"configured"``, else the hashed identity key of
        *access*, the token the manager just put on the client (the stored session's by default).
        """
        if kind is None:
            kind = "unstored" if not replayable else "configured" if cls.__session_token is None else "stored"
        stamp = IdentityStamp.new(cls._replay_identity() if fingerprint is None else fingerprint, replayable, kind)
        with contextlib.suppress(TypeError):  # an object that cannot be weakly referenced
            cls.__client_identities[client] = stamp
        if kind == "configured":
            expected: str | tuple[str, str | None] = ("configured", cls.__user)
        else:
            expected = key_hash(identity_key(access or cls.__session_token or ""))
        _client.note_identity(client, stamp, expected)
        _cache.bind_scope(client)

    @classmethod
    @_routed("current")
    def _cache_scope(cls, client: Any) -> int | None:
        """*client*'s live query-cache scope, or ``None`` for a client the manager did not stamp (or
        one that cannot be weakly referenced, whose reads are never cached): the one place a
        QuerySet asks."""
        return _cache.client_scope(client)

    @classmethod
    @_routed("current")
    def _identity_of(cls, client: Any) -> IdentityStamp | None:
        """*client*'s identity stamp, or ``None`` for a client the manager did not identify."""
        try:
            return cls.__client_identities.get(client)
        except TypeError:
            return None

    @classmethod
    @_routed("current")
    async def authenticate(cls, token: str, *, store: bool = True, refresh: str | None = None) -> None:
        """Authenticate the connection with a JWT obtained earlier.

        The other half of handing ``tokens.access`` to a web client: give it back here on the
        next request and the connection resumes that identity.

        .. warning::
            Like :meth:`signin`, this changes the identity of the whole connection — every
            model shares it. On the embedded engine, of the whole process — every event loop
            and thread — and, as there, the call runs one at a time with model-level
            ``bind=True`` calls and the other connection-level identity methods.

        A failure changes nothing: the previously stored token is left in place, because the
        call that failed never took effect. (Only the reconnect replay drops a stored token,
        and only after the server has rejected the one it was holding.)

        :param store: whether to adopt this token as the identity replayed on reconnect.
        :param refresh: the refresh token that belongs with *token*, when the caller holds the
            matching pair (model-level auth does). Omitted, any previously stored refresh token
            is dropped — a JWT handed in from outside brings none, and pairing a stale one with
            a new identity is worse than having none.
        :raises SurrealDbAuthenticationError: if the token is malformed, expired or revoked.
            A malformed one never reaches the server — the SDK rejects its shape with a plain
            ``ValueError``, which is normalised here like any other authentication failure.
        """
        async with cls._identity_client() as (client, embedded):
            # The SDK's HTTP connection assigns `self.token` BEFORE sending, unlike the WebSocket
            # one. So a rejected token stays stamped on the client and every later request comes
            # back 401 — and since the manager caches that client for the life of the event loop,
            # one bad JWT would break the application permanently. Restore what was there.
            previous = getattr(client, "token", None)

            async def exchange() -> None:
                try:
                    await client.authenticate(token)
                except Exception as exc:
                    with contextlib.suppress(Exception):
                        client.token = previous
                    raise wrap_auth_error(exc, "authenticate") from exc

            await (cls._embedded_exchange(client, exchange) if embedded else exchange())

            if store:
                # A JWT handed in from outside brings no refresh token with it, so the previous
                # session's one is dropped rather than left paired with an identity it cannot
                # renew. A caller that *does* hold the matching pair passes refresh=.
                cls._set_stored(AuthTokens(token, refresh))
            cls._stamp_identity(client, replayable=store, kind="stored" if store else "unstored", access=token)
            if not embedded:
                cls._identity_restored()

    @classmethod
    @_routed("current")
    async def invalidate(cls) -> None:
        """End the current session and return the connection to its configured identity.

        ::

            await SurrealDBConnectionManager.invalidate()   # log the record user out

        This is the only portable way to end a record session. Up to SurrealDB 3.2.x (and on
        the whole 2.x line) signing in as a system user swaps the permissions but leaves
        ``$auth`` pointing at the record, so ``info()`` would keep reporting it; 3.3.0 clears
        the identity on such a signin, but code that must run on every supported line should
        not rely on that.

        On a server URL (v0.51.0) this event loop's client is **replaced**: the previous one refuses every further
        request at once (``SurrealDbConnectionError``, not retryable; an interactive transaction open on it fails at
        its next statement, and its live queries end) and is closed once its requests in progress are done. The stored
        session is forgotten, and a new client is opened at the configured identity — signed in from the credentials
        given to :meth:`set_connection`, and renewed before its token expires like any client the manager opens. No
        request is answered as the previous identity through the ORM afterwards; other event loops' clients keep
        theirs until they are replaced. "Log the record user out, back to the application's own identity", not "break
        the connection". An HTTP client the application kept from :meth:`get_client` is not refused: it holds no
        socket and keeps sending its token.

        On the embedded engine (``mem://``, ``surrealkv://<path>`` …) nobody is signed in: the
        anonymous session *is* the in-process owner, with full access, so the stored token is
        forgotten, the configured namespace and database are selected again, and :meth:`info`
        then returns ``None``. It is the session of the whole process — every event loop and
        thread — held from the ``invalidate()`` to the new selection, so the call runs one at a
        time with model-level ``bind=True`` calls and the other connection-level identity
        methods. If that selection fails, nothing is closed (no ``mem://`` data is lost): the
        session is already the owner, and the next :meth:`get_client` selects again. Only the
        engine's session changes: an event loop whose server connection dropped while signed in
        with ``store=False`` still raises once the server URL is set back with :meth:`set_url`,
        or after an ``embedded_database()`` block — as after :meth:`close_connection` on the
        engine, or any identity set on it. :meth:`set_connection` ends that state: a new
        configuration is a choice of identity.

        :raises SurrealDbAuthenticationError: if the server refuses either step. On a server URL, when the new client
            cannot be opened — the configured credentials refused, or the server not reachable — its
            ``SurrealDbConnectionError`` is the ``__cause__`` (its ``retryable`` tells the two apart); the stored
            session is already forgotten and the previous client already refused, and the next :meth:`get_client`
            opens a client again.
        """
        while is_embedded_url(cls.__url):
            async with cls._exclusive_embedded_client() as shared:
                if shared is not None:
                    # Still holding the session: nobody signs in between the owner and the selection.
                    await cls._reselect_after_invalidate(shared)
                    return
        await cls._invalidate_server_client()

    @classmethod
    @_routed("current")
    async def _invalidate_server_client(cls) -> None:
        """The server half of :meth:`invalidate` (v0.51.0): replace this event loop's client with a new one at the
        configured identity, under the loop's open lock, so no other call publishes a client meanwhile."""
        _cache.reaching()
        loop = asyncio.get_running_loop()
        cls.__prune_dead_loops()
        require_supported_url(cls.__url)
        cls.require_connection()
        reason = _closed_text("invalidate()")
        lock = cls.__open_locks.get(loop)
        if lock is None:
            lock = cls.__open_locks[loop] = asyncio.Lock()
        async with lock:
            previous = cls.__clients.pop(loop, None)
            if previous is not None:
                # Nothing more is sent under the previous identity through the ORM.
                _cache.retire_client(previous)
                _client.refuse(previous, reason)
                for candidate in (previous, getattr(previous, "_connection", None)):
                    for key in _live_keys(candidate):
                        mark_killed(key)
            cls._set_stored(None)
            try:
                await cls._connect_for_loop(loop)
            except Exception as exc:
                raise wrap_auth_error(exc, "invalidate (restoring the configured identity)") from exc
            finally:
                if previous is not None:
                    _spawn_retire_when_idle(previous, reason, timeout=cls._reconnect_drain_timeout)
        cls._identity_restored()

    @classmethod
    @_routed("current")
    async def _reselect_after_invalidate(cls, client: Any) -> None:
        """The embedded half of :meth:`invalidate`: back to the in-process owner
        (:meth:`_back_to_embedded_owner`, v0.50.0), the stored session forgotten once the previous identity ended,
        then the selection restored. Caller holds the guard (:meth:`_identity_client`): the guard is not re-entrant.

        No configured sign-in (the engine has no system user on a fresh database, and the owner is
        what a reconnect restores). The slot's selection is stale until ``use()`` succeeds, so
        nobody takes the fast path meanwhile; on failure it stays stale — the next
        :meth:`get_client` selects again — and nothing is closed: :meth:`close_connection` would
        discard a ``mem://`` database.

        :raises SurrealDbConnectionError: the return to the owner failed (the stored session is kept when the previous
            identity did not end).
        :raises SurrealDbAuthenticationError: ``use()`` failed.
        """
        held = cls.__embedded_client is client
        if held:
            cls.__embedded_selection = None
        await cls._back_to_embedded_owner(client, ended=cls.clear_session)
        cls.clear_session()  # also when the session already was the owner
        namespace, database = cls.__namespace, cls.__database
        try:
            if namespace is not None and database is not None:
                await client.use(namespace, database)
        except Exception as exc:
            raise wrap_auth_error(exc, "invalidate (restoring the configured identity)") from exc
        if held:
            cls.__embedded_selection = (namespace, database)
        # Back at the configured identity — exactly what a reopen restores. A server loop's
        # lost-identity state is left as it is: the engine's owner says nothing about it.
        cls._stamp_identity(client, replayable=True, kind="configured")

    @classmethod
    @_routed("current")
    def clear_session(cls) -> None:
        """Forget the stored tokens without touching the server or the connection settings.

        The local counterpart to :meth:`invalidate`: that one ends the session on the server
        and costs two round trips, while this simply stops the manager replaying an identity
        on the next connection. Useful when an application drops a user locally, and in tests
        that must not leak a token into the next one.

        The **current** connection keeps whatever identity it already has; only the replay is
        forgotten. Call :meth:`invalidate` when you mean to log out for real.
        """
        cls._set_stored(None)

    @classmethod
    @_routed("current")
    def is_authenticated(cls) -> bool:
        """Whether the manager holds a session token it will replay on reconnect.

        This answers "has someone signed in through the ORM", **not** "is the connection
        usable": a connection with no session token is still authenticated as the configured
        user and works normally.

        :return: True if a session token is stored, False otherwise.
        """
        return cls.__session_token is not None

    @classmethod
    @_routed("current")
    def get_session_token(cls) -> str | None:
        """The stored access token (JWT), or ``None``.

        Useful for putting the token in a web session so a later request can restore the
        identity with :meth:`authenticate`. It is a credential — do not log it.

        :return: The stored access token, or None if no session is held.
        """
        return cls.__session_token

    @classmethod
    @_routed("current")
    def get_refresh_token(cls) -> str | None:
        """The stored refresh token, or ``None``.

        Populated only on SurrealDB 3.x, and only when the access method declares
        ``WITH REFRESH``; 2.6.x cannot parse that clause, so it is always ``None`` there.

        :return: The stored refresh token, or None if there is none.
        """
        return cls.__refresh_token

    # ------------------------------------------------------------------
    # The stored session: one writer, one renewal (v0.51.0)
    # ------------------------------------------------------------------

    @classmethod
    @_routed("current")
    def _stored(cls) -> AuthTokens | None:
        """The stored session as a pair, or ``None`` when none is stored."""
        access = cls.__session_token
        return None if access is None else AuthTokens(access, cls.__refresh_token)

    @classmethod
    @_routed("current")
    def _stores_identity(cls, access: str) -> bool:
        """Whether the stored session is, right now, the identity the token *access* stands for (by identity key: a
        token renewed since counts as the same)."""
        stored = cls._stored()
        return stored is not None and _same_identity(stored.access, access)

    @staticmethod
    def _renewal_outcome(spent: AuthTokens, stored: AuthTokens | None) -> AuthTokens:
        """What a renewal of *spent* hands back once the stored session is *stored* instead (renewed by another task,
        or set by an identity call while the exchange ran): *stored*, while it can be renewed and still is the
        identity *spent* stood for — never a pair that is not stored, nor another identity's.

        :raises SurrealDbAuthenticationError: no refresh token is stored, or another identity's session is.
        """
        if stored is None or stored.refresh is None:
            raise SurrealDbAuthenticationError("No refresh token is stored to renew the session with.")
        if not _same_identity(stored.access, spent.access):
            raise SurrealDbAuthenticationError(_RENEWAL_SUPERSEDED_TEXT)
        return stored

    @classmethod
    @_routed("current")
    def _set_stored(
        cls,
        new: AuthTokens | None,
        *,
        expected: AuthTokens | None | _Any = _ANY,
        ending: "concurrent.futures.Future[AuthTokens] | None" = None,
    ) -> bool:
        """Store *new* as the session (``None`` forgets it), but only while the stored pair still is *expected*.

        The only writer of the stored session: a compare-and-set under the connection's session lock, so a renewal
        or a refusal that lands late never replaces a session stored meanwhile (:data:`_ANY`, the default, replaces
        unconditionally). When the pair changed, the ``"auth"`` event is announced with *new*, after the lock is
        released; nothing is announced when nothing changed.

        :param ending: the renewal in progress (:meth:`_renew_stored`) this write concludes: it stops being the
            renewal in progress in the same locked step, so no caller sees the new pair next to the old renewal.
        :return: whether the stored pair was *expected*, so that the stored session is *new* now.
        """
        with cls.__session_lock:
            current = cls._stored()
            matched = expected is _ANY or current == expected
            changed = matched and current != new
            if changed:
                cls.__session_token = None if new is None else new.access
                cls.__refresh_token = None if new is None else new.refresh
            if ending is not None and cls.__renewing is ending:
                cls.__renewing = None
        if changed:
            cls._emit_auth(new)
        return matched

    @classmethod
    @_routed("current")
    def _forget_refused(cls, access: str) -> None:
        """Forget the stored session while its access token still is *access*, the one the server refused, whatever
        its refresh token is now (a revocation may have dropped it); a session stored or rotated since stays."""
        while True:
            current = cls._stored()
            if current is None or current.access != access or cls._set_stored(None, expected=current):
                return

    @classmethod
    @_routed("current")
    def _emit_auth(cls, tokens: AuthTokens | None) -> None:
        """Announce a change of the stored session to the connection's ``"auth"`` listeners (:meth:`on`)."""
        cls._emit("auth", tokens)

    @classmethod
    @_routed("current")
    async def _renew_stored(cls, spent: AuthTokens) -> AuthTokens:
        """Renew the stored session with its refresh token: the one place the ORM spends it.

        Single-flight per connection, across event loops and threads: while a renewal runs, every other caller waits
        for its outcome instead of spending the token again. When the stored pair is no longer *spent* (renewed
        meanwhile), it is returned without any exchange. The exchange runs on a short-lived anonymous client, so no
        shared client ever holds the new refresh token; its outcome is stored with a compare-and-set on *spent*. When
        that fails (an identity call stored a session while the exchange ran), the pair stored then is handed back,
        as when it was renewed meanwhile (:meth:`_renewal_outcome`): never the exchange's pair, which was not stored.

        :param spent: the stored pair to renew.
        :return: the stored pair after the renewal, always of the identity *spent* stood for.
        :raises SurrealDbAuthenticationError: no refresh token is stored (or the session was forgotten); another
            identity's session is stored (a ``signin`` or an ``authenticate`` before or during the exchange); the
            server refused the token (the refresh token is then forgotten, unless the stored session changed
            meanwhile); the server cannot renew a session (SurrealDB 2.x: the SDK's error is the ``__cause__``; the
            session is kept).
        :raises SurrealDbConnectionError: the exchange could not reach the server or lost its answer; the session is
            kept (the server may or may not have spent the token: the next use finds out).
        """
        with cls.__session_lock:
            stored = cls._stored()
            if stored != spent:
                return cls._renewal_outcome(spent, stored)
            if spent.refresh is None:
                raise SurrealDbAuthenticationError("No refresh token is stored to renew the session with.")
            pending: concurrent.futures.Future[AuthTokens] | None = cls.__renewing
            if pending is None:
                renewal: concurrent.futures.Future[AuthTokens] = concurrent.futures.Future()
                # Running from the start: a waiter that is cancelled never cancels the renewal itself.
                renewal.set_running_or_notify_cancel()
                cls.__renewing = renewal
        if pending is not None:
            return await asyncio.wrap_future(pending)
        return await cls._own_renewal(spent, spent.refresh, renewal)

    @classmethod
    @_routed("current")
    async def _own_renewal(
        cls, spent: AuthTokens, refresh: str, renewal: "concurrent.futures.Future[AuthTokens]"
    ) -> AuthTokens:
        """The renewal :meth:`_renew_stored` owns: exchange, store, then hand the outcome to the waiters."""
        try:
            try:
                async with cls.ephemeral_client() as client:
                    answer = await _client.refresh(client, spent.access, refresh)
            except SurrealDbConnectionError:
                raise
            except UnsupportedFeatureError as exc:
                raise SurrealDbAuthenticationError(
                    f"The server cannot renew the stored session (refresh tokens need SurrealDB 3.x): {exc}"
                ) from exc
            except ServerError as exc:
                # Refused: the refresh token is forgotten, unless the stored session changed meanwhile.
                cls._set_stored(AuthTokens(spent.access, None), expected=spent, ending=renewal)
                raise wrap_auth_error(exc, "the renewal of the stored session") from exc
            except Exception as exc:
                raise wrap_auth_error(exc, "the renewal of the stored session") from exc
            access = getattr(answer, "access", None)
            if not access:
                raise SurrealDbAuthenticationError("The server returned no access token for the renewal.")
            renewed = AuthTokens(access, getattr(answer, "refresh", None))
            if not cls._set_stored(renewed, expected=spent, ending=renewal):
                # Stored meanwhile by an identity call: what the waiters get is what is stored, or why not.
                renewed = cls._renewal_outcome(spent, cls._stored())
            renewal.set_result(renewed)
            return renewed
        except BaseException as exc:
            cls._fail_flight(renewal, exc)
            raise

    @classmethod
    @_routed("current")
    def _fail_flight(cls, flight: "concurrent.futures.Future[AuthTokens]", exc: BaseException) -> None:
        """End *flight* — the renewal, or the revocation, in progress — on *exc*: it stops being in progress and its
        waiters get *exc*; a cancellation (or an interruption) reaches them as a retryable connection error, since
        the token may or may not be spent and the session is kept."""
        with cls.__session_lock:
            if cls.__renewing is flight:
                cls.__renewing = None
        if isinstance(exc, Exception):
            flight.set_exception(exc)
        else:
            interrupted = SurrealDbConnectionError(_RENEWAL_INTERRUPTED)
            interrupted.retryable = True
            flight.set_exception(interrupted)

    # ------------------------------------------------------------------
    # Token operations (v0.51.0)
    # ------------------------------------------------------------------

    @classmethod
    @_routed("current")
    def _refreshable(cls, operation: str, purpose: str) -> AuthTokens:
        """The stored session, when *operation* can act on its refresh token; checked before any request.

        :raises SurrealDbAuthenticationError: on the embedded engine, or when no refresh token is stored.
        """
        cls.require_connection()
        if cls.is_embedded():
            raise SurrealDbAuthenticationError(
                f"{operation} is not available on the embedded engine: it keeps no refresh token to {purpose}."
            )
        stored = cls._stored()
        if stored is None or stored.refresh is None:
            raise SurrealDbAuthenticationError(f"No refresh token is stored to {purpose}.")
        return stored

    @classmethod
    @_routed("current")
    async def refresh_tokens(cls) -> AuthTokens:
        """Renew the stored session now with its stored refresh token, and return the new pair — SurrealDB 3.x.

        ::

            tokens = await SurrealDBConnectionManager.refresh_tokens()   # the stored pair, rotated

        The pair is exchanged on a short-lived connection of its own, stored, returned and announced to the ``"auth"``
        listeners (:meth:`on`). This event loop's client, when it carries the stored session, is authenticated with
        the new access token (same identity: ``$auth`` is unchanged); if it cannot be, it keeps the previous access
        token until that one expires, and the renewed session stays stored. Other event loops' clients take the new
        access token at their next reconnect.

        The stored refresh token has one owner: concurrent calls, on any event loops, spend it **once** and all return
        the same pair. Refresh tokens rotate: the one spent is refused from then on.

        :return: the stored pair after the renewal.
        :raises SurrealDbAuthenticationError: before any request, when no refresh token is stored (none was issued:
            a system user, an access method without ``WITH REFRESH``, :meth:`revoke_tokens`), on SurrealDB 2.x (no
            refresh tokens: the SDK's error is the ``__cause__``) and on an embedded URL. When the server refuses the
            token: the refresh token is then forgotten (:meth:`get_refresh_token` returns ``None``, the access token
            stays), unless another task or event loop rotated the pair meanwhile. When another identity's session was
            stored while the renewal ran (:meth:`signin`, :meth:`authenticate`): that session stays.
        :raises SurrealDbConnectionError: the exchange could not reach the server or lost its answer; the stored
            session is kept (the next use finds out whether the token was spent).
        """
        renewed = await cls._renew_stored(cls._refreshable("refresh_tokens()", "renew the session with"))
        await cls._carry_stored_session()
        return renewed

    @classmethod
    @_routed("current")
    async def _carry_stored_session(cls) -> None:
        """Authenticate this event loop's client with the stored access token, when the client carries the stored
        session: what :meth:`refresh_tokens` does after a renewal. A client that cannot take it keeps its token."""
        client = cls._cached_client()
        stamp = None if client is None else cls._identity_of(client)
        stored = cls._stored()
        if stamp is None or stamp.kind != "stored" or stored is None:
            return
        # See authenticate(): the SDK's HTTP client stamps the token before sending; a refusal puts it back.
        previous = getattr(client, "token", None)
        try:
            await client.authenticate(stored.access)
        except Exception as exc:
            _put_back(client, stored.access, previous)
            logger.warning(
                "This event loop's SurrealDB connection could not take the new access token (%s); it keeps the "
                "previous one until it expires.",
                type(exc).__name__,
            )
            return
        if cls._identity_of(client) != stamp or not cls._stores_identity(stored.access):
            # Another identity call landed meanwhile: what it put on the client stays.
            _put_back(client, stored.access, previous)
            return
        cls._stamp_identity(client, replayable=True, kind="stored", access=stored.access)

    @classmethod
    @_routed("current")
    async def revoke_tokens(cls) -> None:
        """Revoke the stored refresh token on the server and forget it; the session stays signed in — SurrealDB 3.x.

        ::

            await SurrealDBConnectionManager.revoke_tokens()   # no renewal from now on

        Waits for a renewal in progress first (on any event loop), then revokes the stored refresh token on a
        short-lived connection of its own, so the server never exchanges it again, and forgets it: the ``"auth"``
        listeners (:meth:`on`) get the pair with ``refresh=None``. The access token stays stored and the connection
        keeps working with it until it expires. A renewal asked for meanwhile waits for the revocation, then fails.

        :raises SurrealDbAuthenticationError: as :meth:`refresh_tokens` — before any request without a stored refresh
            token, on SurrealDB 2.x (the SDK's error as ``__cause__``) and on an embedded URL; when the server refuses
            the revocation, the refresh token is forgotten all the same.
        :raises SurrealDbConnectionError: the revocation could not reach the server or lost its answer; the stored
            session is kept.
        """
        while True:
            stored = cls._refreshable("revoke_tokens()", "revoke")
            with cls.__session_lock:
                pending: concurrent.futures.Future[AuthTokens] | None = cls.__renewing
                if pending is None and cls._stored() == stored:
                    revocation: concurrent.futures.Future[AuthTokens] = concurrent.futures.Future()
                    revocation.set_running_or_notify_cancel()
                    cls.__renewing = revocation
                    break
            if pending is not None:
                with contextlib.suppress(Exception):  # the renewal's outcome is its caller's to report
                    await asyncio.wrap_future(pending)
        refresh = cast(str, stored.refresh)
        try:
            try:
                async with cls.ephemeral_client() as client:
                    await _client.revoke(client, stored.access, refresh)
            except SurrealDbConnectionError:
                raise
            except UnsupportedFeatureError as exc:
                raise SurrealDbAuthenticationError(
                    f"The server cannot revoke the stored refresh token (refresh tokens need SurrealDB 3.x): {exc}"
                ) from exc
            except ServerError as exc:
                # Refused: the token cannot be exchanged either way, so it is forgotten as a refused renewal's is.
                cls._set_stored(AuthTokens(stored.access, None), expected=stored, ending=revocation)
                raise wrap_auth_error(exc, "the revocation of the stored refresh token") from exc
            except Exception as exc:
                raise wrap_auth_error(exc, "the revocation of the stored refresh token") from exc
            cls._set_stored(AuthTokens(stored.access, None), expected=stored, ending=revocation)
            revocation.set_exception(SurrealDbAuthenticationError(_REVOKED_TEXT))
        except BaseException as exc:
            cls._fail_flight(revocation, exc)
            raise

    @classmethod
    @_routed("current")
    async def info(cls, *, return_type: Any = None) -> Any:
        """Return the record the connection is authenticated as, or ``None``.

        ::

            me = await SurrealDBConnectionManager.info()                    # dict | None
            me = await SurrealDBConnectionManager.info(return_type=User)    # User | None

        ``None`` means "no record to report", and it has **two** causes worth telling apart:

        - the session is a system user (root, namespace or database), which is not a record —
          or, on the embedded engine, the anonymous in-process owner (no sign-in, or after
          :meth:`invalidate`);
        - the session *is* a record user, but the record's table does not grant it ``select``
          on itself, so the server returns nothing. This one is quiet and catches people out:
          the signin succeeded and ``$auth`` is set, yet ``info()`` reports nothing. Grant the
          table something like ``PERMISSIONS FOR select WHERE id = $auth.id``.

        Because that second case is a permissions problem, a ``None`` is passed straight
        through even when *return_type* is given, rather than failing validation against a
        model that was never the culprit.

        .. note::
            Up to SurrealDB 3.2.x, and on the 2.x line, signing in as a system user swaps the
            permissions but leaves ``$auth`` in place, so this can still report the record from
            an earlier record session. SurrealDB 3.3.0 clears the identity on that signin and
            this returns ``None``. :meth:`invalidate` ends a record session on every line.

        :param return_type: a type annotation to coerce the record into — a Pydantic model, a
            dataclass, or anything else Pydantic can adapt. ``None`` returns the raw mapping.
        :raises SurrealDbAuthenticationError: if the session is anonymous on a server (the
            embedded engine's anonymous session returns ``None``), or the server otherwise refuses.
        :raises SurrealDbValidationError: if a non-``None`` record does not fit *return_type*.
        """
        client = await cls.get_client()
        try:
            value = await client.info()
        except Exception as exc:
            raise wrap_auth_error(exc, "info") from exc

        if value is None:
            return None
        # Outside the try: SurrealDbValidationError must not be downgraded to an auth error.
        return cls._coerce_result(value, return_type, "info()")

    @classmethod
    @_routed("current")
    async def call_function(
        cls,
        function: str,
        args: Sequence[Any] | None = None,
        *,
        params: Mapping[str, Any] | None = None,
        return_type: Any = None,
        tx: Transaction | None = None,
    ) -> Any:
        """Call a custom server-side function declared with ``DEFINE FUNCTION fn::…``.

        Arguments are **bound as query parameters**, never formatted into the statement::

            total = await SurrealDBConnectionManager.call_function("fn::cart_total", [cart_id])

        The ``fn::`` prefix is added when absent, so ``"cart_total"`` and ``"fn::cart_total"``
        are the same call. SurrealQL function arguments are **positional**, so *args* is a
        sequence in declaration order.

        The name itself is interpolated (SurrealQL takes no bound parameter in call position)
        and is therefore validated first — an invalid name raises ``ValueError`` before any
        query is issued.

        Pass ``return_type`` to convert the result — any annotation Pydantic can adapt works,
        so a model, a dataclass, a scalar and a generic are all one code path::

            lock = await SurrealDBConnectionManager.call_function(
                "fn::acquire_lock", [table_id, pod_id], return_type=LockResult,
            )
            locks = await SurrealDBConnectionManager.call_function(
                "fn::all_locks", return_type=list[LockResult],
            )

        Or pass ``params`` to name the arguments instead of ordering them. SurrealQL has no
        named arguments, so the ORM reads the function's declared signature (via
        ``INFO FOR DB``, cached) and orders them for you — the mapping's own order is
        irrelevant::

            await SurrealDBConnectionManager.call_function(
                "fn::acquire_lock", params={"pod_id": pod_id, "table_id": table_id},
            )

        :param function: ``"fn::name"``, ``"name"``, or a nested ``"fn::namespace::name"``.
        :param args: positional arguments, in the function's declaration order.
        :param params: named arguments, ordered by the declared signature. Mutually
            exclusive with *args*.
        :param return_type: a type annotation to coerce the result into; ``None`` returns it raw.
        :return: the function's return value; ``None`` when it returns ``NONE``.
        :raises ValueError: if the function name is not an identifier path, if both *args* and
            *params* are given, or if *params* does not match the declared parameters.
        :raises SurrealDbNotFoundError: if the server has no such function.
        :raises SurrealDbValidationError: if the result does not fit ``return_type``.
        :raises SurrealDbError: for any other database failure, and before anything when *tx* belongs to another
            connection than the current one (v0.29.0).
        """
        check_call_transaction(cls._connection_name or "default", tx)
        if args is not None and params is not None:
            raise ValueError(
                "Pass either 'args' (positional) or 'params' (named), not both — they are two "
                "ways to supply the same arguments."
            )
        if return_type is not None and tx is not None and not tx.is_interactive:
            raise ValueError(
                "return_type= cannot be used with a buffered transaction: the call is queued "
                "and returns no value until commit. Drop return_type=, or use a WebSocket "
                "connection to SurrealDB 3.x (interactive transactions)."
            )

        if isinstance(args, str | bytes):
            raise TypeError(
                f"'args' must be a sequence of arguments, not {type(args).__name__!r} — a string "
                "would be bound one character per argument. Wrap it: args=[value]."
            )

        name = normalize_function_name(function)

        client = await cls.get_client()
        values: Sequence[Any] = args if args is not None else []
        if params is not None:
            values = await cls._resolve_named_args(client, name, params)

        statement, variables = build_call_statement(name, values)
        variables = _encoding.encode(variables)

        if tx is not None:
            try:
                # Buffered: queued, returns None. Interactive: runs now, returns the value.
                raw = await tx.add(statement, variables)
            except SurrealDbConflictError:
                # A retryable conflict must keep its type: retry_on_conflict dispatches on it.
                raise
            except Exception as exc:
                # Includes the SurrealDbError the transaction layer already raised, so a call
                # to a missing function is still classified as SurrealDbNotFoundError here.
                raise cls._wrap_call_error(exc, name) from exc
            # Coercion happens OUTSIDE the try: SurrealDbValidationError does not subclass
            # SurrealDbError, so catching it here would silently downgrade it.
            return cls._coerce_result(raw, return_type, repr(name))
        try:
            value = await _client.query(client, statement, variables)
        except Exception as exc:
            raise cls._wrap_call_error(exc, name) from exc

        return cls._coerce_result(value, return_type, repr(name))

    @staticmethod
    def _coerce_result(value: Any, return_type: Any, subject: str) -> Any:
        """Convert a server value to *return_type*, or return it untouched.

        One ``TypeAdapter`` covers every shape a caller might ask for — a Pydantic model, a
        dataclass, ``list[Model]``, ``int``, ``datetime`` — so there is no per-kind branching
        to keep in sync. Shared by ``call_function()`` and ``info()``; *subject* is what the
        error message names as the source, already formatted (``repr(name)`` for a stored
        function, ``"info()"`` for the session record).
        """
        if return_type is None:
            return value
        try:
            return _type_adapter(return_type).validate_python(value)
        except ValidationError as exc:
            raise SurrealDbValidationError(f"The value returned by {subject} does not fit {return_type!r}: {exc}") from exc

    @classmethod
    @_routed("current")
    async def _resolve_named_args(cls, client: Any, function: str, params: Mapping[str, Any]) -> list[Any]:
        """Order *params* by the function's declared signature.

        A stale cached signature self-heals: when the keys do not match, the entry is dropped,
        the signature re-read **once**, and only a second mismatch raises. That way a function
        redefined at runtime resolves instead of failing on a cache the caller cannot see.

        A redefinition through :meth:`define_function` or :meth:`remove_function` (v0.31.0) is
        picked up at once, whatever the order of its parameters: both drop the function's cached
        signature themselves (and again when their transaction commits), on every connection of
        this process to the same namespace and database, whatever its URL. The one redefinition
        this cannot catch is a **reorder** of the same parameter names it was not told about — by
        raw DDL (``client.query("DEFINE FUNCTION …")``) or from another process: *params* is a
        mapping and carries no order of its own, so there is nothing to compare the cached order
        against, and re-reading on every call would defeat the cache. After such a redefinition,
        call :meth:`clear_function_signature_cache`.

        One window remains: a redefinition that lands between this call's signature read and its
        ``CALL`` can bind this one call in the order it read, a signature the cache never keeps.
        """
        key = (cls.__url, cls.__namespace, cls.__database, function)
        was_cached = key in cls.__function_signatures
        expected = await cls._function_signature(client, function)
        if set(params) != set(expected) and was_cached:
            # Only worth a second round trip if the first answer came from the cache; a freshly
            # read signature that already disagrees will not change on re-reading.
            expected = await cls._function_signature(client, function, refresh=True)
        if set(params) != set(expected):
            raise ValueError(
                f"Arguments for {function!r} do not match its declared parameters. "
                f"Expected {list(expected)}, got {sorted(params)}."
            )
        return [params[name] for name in expected]

    @classmethod
    @_routed("current")
    async def _function_signature(cls, client: Any, function: str, refresh: bool = False) -> tuple[str, ...]:
        """Return the declared parameter names of *function*, in order, caching the result.

        The read goes through ``client.query()`` directly and never through an open
        transaction: buffered transactions forbid reads, and routing it through one would make
        ``params=`` unusable inside a transaction for no benefit — a schema read needs no
        transactional isolation.

        A read can be overtaken: the signature may be dropped (:meth:`_forget_function_signature`,
        :meth:`clear_function_signature_cache`) while its ``INFO FOR DB`` answer, the order from
        before a redefinition, is on its way back. Each read therefore notes the process-wide count
        of those drops first and stores its answer only if the count has not moved; otherwise it
        reads once more — a drop comes once the DDL is applied, after the commit with ``tx=``, so
        that read sees the new order — and a second read overtaken too is returned, never stored.
        """
        key = (cls.__url, cls.__namespace, cls.__database, function)
        if refresh:
            cls.__function_signatures.pop(key, None)
        elif key in cls.__function_signatures:
            return cls.__function_signatures[key]

        epoch = _signature_epoch
        signature = await _read_function_signature(client, function)
        if epoch != _signature_epoch:
            epoch = _signature_epoch
            signature = await _read_function_signature(client, function)
            if epoch != _signature_epoch:
                return signature
        # No await between the comparison and the store: a drop cannot slip in between.
        cls.__function_signatures[key] = signature
        return signature

    @classmethod
    @_routed("current")
    def clear_function_signature_cache(cls) -> None:
        """Forget every cached stored-function signature.

        Called by :meth:`unset_connection`; also useful in tests, and **required** after
        redefining a function by raw DDL with the same parameter names in a different order —
        the only staleness :meth:`_resolve_named_args` cannot self-heal (:meth:`define_function`
        and :meth:`remove_function` drop the signature themselves, on every connection of this
        process to the same namespace and database, whatever its URL).
        """
        _bump_signature_epoch()
        cls.__function_signatures.clear()

    @classmethod
    @_routed("current")
    def function_signature_cache_size(cls) -> int:
        """Number of cached stored-function signatures (introspection aid)."""
        return len(cls.__function_signatures)

    @staticmethod
    def _wrap_call_error(exc: Exception, function: str) -> Exception:
        """Map an SDK exception raised by a stored-function call to the ORM hierarchy.

        A missing function is reported differently by each DB line — SurrealDB 3.x says
        ``Function 'fn::x' not found: The function 'fn::x' does not exist`` while 2.6.x says
        only ``The function 'fn::x' does not exist`` — so the shared substring is what is
        matched, and callers assert on the exception type rather than the wording.
        """
        message = str(exc)
        missing = ("does not exist" in message or "not found" in message.lower()) and function in message
        if missing:
            return SurrealDbNotFoundError(f"Stored function {function!r} does not exist: {message}")
        return SurrealDbError(f"Call to stored function {function!r} failed: {message}")

    # ------------------------------------------------------------------
    # Server-side events (v0.31.0)
    # ------------------------------------------------------------------

    @classmethod
    @_routed("current")
    async def define_event(cls, event: Event, table: str, *, overwrite: bool = True, tx: Transaction | None = None) -> str:
        """Define the server-side *event* on *table* — any table, with or without a model — and return the statement.

        Runs on the current connection (the innermost ``using()`` block's, else the default one), like
        :meth:`call_function`::

            stock_guard = Event(
                "stock_guard", when="$event != 'DELETE' AND $after.stock < 0", then="THROW 'stock cannot go below zero'"
            )
            await SurrealDBConnectionManager.define_event(stock_guard, "product")
            # 'DEFINE EVENT OVERWRITE `stock_guard` ON `product` WHEN $event != 'DELETE' AND $after.stock < 0 THEN { … };'

        The statement is ``event.ddl(table, overwrite=overwrite)``. The event's expressions are written into the
        DDL as given: they are trusted application code, never user input (``Event`` checks them for mistakes
        only). A table that does not exist yet is created by SurrealDB (schemaless). Applying needs a session
        allowed to define (a system user such as root, or a namespace or database ``OWNER``/``EDITOR``). For a
        model's declared events, use ``Model.define_events()``.

        :param event: the :class:`~surreal_orm_lite.schema.Event` to define.
        :param table: the table's name, an identifier (letters, digits, underscores; not starting with a digit).
        :param overwrite: ``True`` (default) redefines an existing event (``OVERWRITE``), ``False`` keeps it
            (``IF NOT EXISTS``).
        :param tx: optional transaction the statement is applied with.
        :return: the statement applied.
        :raises TypeError: *event* is not an ``Event``, *table* not a ``str``, *overwrite* not a ``bool``.
        :raises ValueError: *table* is not an identifier.
        :raises SurrealDbError: *event* has ``async_mode=True`` and the connection runs SurrealDB 2.x or the
            embedded engine — before any DDL; *tx* belongs to another connection — before any request; the server
            refused the statement (``Can't apply event definition: 'stock_guard' on table 'product' -> …``:
            without *tx*, a refusal names the event and its table, never its statement, whose ``when`` and
            ``then`` may hold a secret). In a buffered transaction (*tx* over HTTP, on SurrealDB 2.x or the
            embedded engine) the statement is only queued: a refusal comes back when the block commits, as the
            transaction's own error, never as ``SurrealDbAuthenticationError``. With *tx*, an error raised when the transaction ends gives the server's reason and the statement's position, without the server's excerpt of the statement (#278).
        :raises SurrealDbAuthenticationError: the session may not define events.
        """
        check_call_transaction(cls._connection_name or "default", tx, operation="define_event()")
        if not isinstance(event, Event):
            raise TypeError(f"define_event() takes an Event, got {type(event).__name__}.")
        statement = event.ddl(table, overwrite=overwrite)
        client = await cls.get_client()
        await ensure_async_events_supported(client, (event,), embedded=cls.is_embedded())
        subjects = [event_subject(event.name, table)]
        await apply_ddl_statements([statement], client=client, tx=tx, what="event", classify=True, subjects=subjects)
        return statement

    @classmethod
    @_routed("current")
    async def remove_event(cls, event: str, table: str, *, missing_ok: bool = True, tx: Transaction | None = None) -> str:
        """Remove the server-side event named *event* from *table* and return the statement applied.

        Runs on the current connection (the innermost ``using()`` block's, else the default one)::

            await SurrealDBConnectionManager.remove_event("stock_guard", "product")
            # 'REMOVE EVENT IF EXISTS `stock_guard` ON `product`;'

        :param event: the event's name, an identifier (letters, digits, underscores; not starting with a digit).
        :param table: the table's name, an identifier.
        :param missing_ok: ``True`` (default) emits ``REMOVE EVENT IF EXISTS …``, so a missing event is not an
            error; ``False`` raises ``SurrealDbNotFoundError`` for it.
        :param tx: optional transaction the statement is applied with.
        :return: the statement applied.
        :raises TypeError: *event* or *table* is not a ``str``, *missing_ok* not a ``bool``.
        :raises ValueError: *event* or *table* is not an identifier.
        :raises SurrealDbNotFoundError: ``missing_ok=False`` and the table has no such event.
        :raises SurrealDbAuthenticationError: the session may not remove events.
        :raises SurrealDbError: *tx* belongs to another connection — before any request; any other refusal.
            In a buffered transaction (*tx* over HTTP, on SurrealDB 2.x or the embedded engine) the statement is
            only queued: a refusal comes back when the block commits, as the transaction's own ``SurrealDbError``,
            never as ``SurrealDbNotFoundError`` or ``SurrealDbAuthenticationError`` — ``missing_ok=False`` included.
        """
        check_call_transaction(cls._connection_name or "default", tx, operation="remove_event()")
        statement = remove_event_statement(event, table, missing_ok)
        client = await cls.get_client()
        await apply_ddl_statements(
            [statement],
            client=client,
            tx=tx,
            what="event",
            kind="removal",
            classify=True,
            subjects=[event_subject(event, table)],
        )
        return statement

    # ------------------------------------------------------------------
    # Stored functions (v0.31.0)
    # ------------------------------------------------------------------

    @classmethod
    @_routed("current")
    async def define_function(
        cls,
        function: str,
        body: str,
        *,
        parameters: Mapping[str, str] | None = None,
        returns: str | None = None,
        permissions: str | None = None,
        comment: str | None = None,
        overwrite: bool = True,
        tx: Transaction | None = None,
    ) -> str:
        """Define the stored function *function* — SurrealDB's ``DEFINE FUNCTION`` — and return the statement applied.

        Runs on the current connection (the innermost ``using()`` block's, else the default one), like
        :meth:`call_function`, which calls what this defines::

            await SurrealDBConnectionManager.define_function(
                "fn::greet",
                "RETURN string::concat('Hello, ', $name, '!');",
                parameters={"name": "string"},
                returns="string",
                comment="Says hello",
            )
            await SurrealDBConnectionManager.call_function("fn::greet", ["Ada"])  # 'Hello, Ada!'

        The statement is ``function_ddl(function, body, ...)`` with the same arguments: *parameters* maps each
        parameter's name (without the ``$``) to its SurrealQL kind, in declaration order — the order of
        ``call_function()``'s positional ``args`` —, and kinds are written in canonical form (``option<int>``). The
        body and a ``WHERE`` permissions condition are written into the DDL as given: they are trusted application
        code, never user input (``function_ddl()`` checks them for mistakes only). Applying needs a session allowed
        to define (a system user such as root, or a namespace or database ``OWNER``/``EDITOR``).

        The function's signature cached by ``call_function(params=)`` is dropped on every connection of this
        process to the same namespace and database, whatever its URL — this one, and an application connection when
        an admin one applies the DDL, over ``http://`` while the application uses ``ws://`` included —, so the next
        ``params=`` call there reads the new one: a redefinition with the same parameters in another order included.
        Another process still needs :meth:`clear_function_signature_cache`. With *tx*, the statement is applied with
        the transaction and the signature is dropped again once it commits.
        ``params=`` reads the signature of the committed schema: inside the transaction that defines a function,
        call it with positional ``args``.

        :param function: ``"fn::name"``, ``"name"`` or a nested ``"fn::namespace::name"``, as ``call_function()``
            takes it.
        :param body: the SurrealQL the function runs, one statement or several separated by ``;``; written in a
            ``{ … }`` block.
        :param parameters: parameter name → SurrealQL kind (``{"name": "string", "times": "option<int>"}``).
        :param returns: the SurrealQL kind of the result, or ``None``.
        :param permissions: ``None`` (SurrealDB's default, ``FULL``), ``"FULL"``, ``"NONE"`` or
            ``"WHERE <condition>"``.
        :param comment: SurrealDB's ``COMMENT``.
        :param overwrite: ``True`` (default) redefines an existing function (``OVERWRITE``), ``False`` keeps it
            (``IF NOT EXISTS``).
        :param tx: optional transaction the statement is applied with.
        :return: the statement applied.
        :raises TypeError: an argument has the wrong type (``function_ddl()``'s checks).
        :raises ValueError: *function* is not a stored-function name, a parameter name is not an identifier or is
            one SurrealDB defines itself, a kind cannot be read, *body* or the permissions condition is not
            well-formed SurrealQL — all before any request.
        :raises SurrealDbAuthenticationError: the session may not define functions.
        :raises SurrealDbError: *tx* belongs to another connection — before any request; the server refused the
            statement (``Can't apply function definition: 'fn::greet' -> …``: without *tx*, a refusal names the
            function, never its statement, whose body may hold a secret). In a buffered transaction (*tx* over HTTP,
            on SurrealDB 2.x or the embedded engine) the statement is only queued: a refusal comes back when the
            block commits, as the transaction's own error, never as ``SurrealDbAuthenticationError``. With *tx*, an error raised when the transaction ends gives the server's reason and the statement's position, without the server's excerpt of the statement (#278).
        """
        check_call_transaction(cls._connection_name or "default", tx, operation="define_function()")
        statement = function_ddl(
            function,
            body,
            parameters=parameters,
            returns=returns,
            permissions=permissions,
            comment=comment,
            overwrite=overwrite,
        )
        name = normalize_function_name(function)
        client = await cls.get_client()
        await apply_ddl_statements([statement], client=client, tx=tx, what="function", classify=True, subjects=[repr(name)])
        cls._forget_function_signature(name)
        # With tx, again after the commit: a params= call before it reads the committed schema, the old signature.
        if tx is not None:

            async def forget() -> None:
                cls._forget_function_signature(name)

            tx.enqueue_post_commit(forget)
        return statement

    @classmethod
    @_routed("current")
    async def remove_function(cls, function: str, *, missing_ok: bool = True, tx: Transaction | None = None) -> str:
        """Remove the stored function *function* and return the statement applied.

        Runs on the current connection (the innermost ``using()`` block's, else the default one)::

            await SurrealDBConnectionManager.remove_function("fn::greet")
            # 'REMOVE FUNCTION IF EXISTS fn::greet;'

        The function's signature cached by ``call_function(params=)`` is dropped on every connection of this process
        to the same namespace and database, whatever its URL, as :meth:`define_function` does, and with *tx* dropped
        again once the transaction commits.

        :param function: ``"fn::name"``, ``"name"`` or a nested ``"fn::namespace::name"``.
        :param missing_ok: ``True`` (default) emits ``REMOVE FUNCTION IF EXISTS …``, so a missing function is not an
            error; ``False`` raises ``SurrealDbNotFoundError`` for it.
        :param tx: optional transaction the statement is applied with.
        :return: the statement applied.
        :raises TypeError: *function* is not a ``str``, *missing_ok* not a ``bool``.
        :raises ValueError: *function* is not a stored-function name.
        :raises SurrealDbNotFoundError: ``missing_ok=False`` and the database has no such function.
        :raises SurrealDbAuthenticationError: the session may not remove functions.
        :raises SurrealDbError: *tx* belongs to another connection — before any request; any other refusal.
            In a buffered transaction (*tx* over HTTP, on SurrealDB 2.x or the embedded engine) the statement is
            only queued: a refusal comes back when the block commits, as the transaction's own ``SurrealDbError``,
            never as ``SurrealDbNotFoundError`` or ``SurrealDbAuthenticationError`` — ``missing_ok=False`` included.
        """
        check_call_transaction(cls._connection_name or "default", tx, operation="remove_function()")
        statement = remove_function_statement(function, missing_ok)
        name = normalize_function_name(function)
        client = await cls.get_client()
        await apply_ddl_statements(
            [statement], client=client, tx=tx, what="function", kind="removal", classify=True, subjects=[repr(name)]
        )
        cls._forget_function_signature(name)
        if tx is not None:

            async def forget() -> None:
                cls._forget_function_signature(name)

            tx.enqueue_post_commit(forget)
        return statement

    @classmethod
    @_routed("current")
    def _forget_function_signature(cls, function: str) -> None:
        """Drop the cached signature of *function* (``"fn::…"``) in this connection's database, on every registered
        connection; never raises.

        Every entry whose ``(namespace, database, function)`` is this connection's goes, **whatever its URL** — an
        admin connection that applies the DDL and the application's connection that calls the function alike. The
        SDK reaches one server under several URLs (``ws://`` or ``http://``, with or without ``/rpc``,
        ``localhost`` or ``127.0.0.1``), and an admin connection read from another setting may spell it otherwise:
        matching the URL too would leave the application's entry behind, and a connection that had cached the old
        order would keep binding ``params=`` in it after a reorder — no error, the arguments swapped. The URL in the
        key guards the lookup (``set_url()`` never serves a signature read elsewhere), not this invalidation:
        dropping the entry of another server's database with the same names only costs one ``INFO FOR DB`` on its
        next ``params=`` call. The registry and each cache are read from a snapshot, without the registry's lock,
        like the ``"every"`` policy.
        """
        target = (cls.__namespace, cls.__database, function)
        _bump_signature_epoch()
        for connection in list(_REGISTRY.values()):
            signatures = connection.__function_signatures
            for key in [key for key in list(signatures) if key[1:] == target]:
                signatures.pop(key, None)

    # ------------------------------------------------------------------
    # Full-text analyzers (v0.35.0)
    # ------------------------------------------------------------------

    @classmethod
    @_routed("current")
    async def define_analyzer(cls, analyzer: Analyzer, *, overwrite: bool = True, tx: Transaction | None = None) -> list[str]:
        """Define the full-text *analyzer* in the database — SurrealDB's ``DEFINE ANALYZER`` — redefining it only when
        it changed, and return the statements applied (``[]`` when nothing changed).

        Runs on the current connection (the innermost ``using()`` block's, else the default one), like
        :meth:`define_function`. An analyzer belongs to the database, not to a table: one any index may name with
        ``Index(..., search_analyzer="<name>")``, which ``define_indexes()`` requires to exist::

            ENGLISH = Analyzer("english", ["class", "blank"], ["lowercase", "ascii", "snowball(english)"])
            await SurrealDBConnectionManager.define_analyzer(ENGLISH)
            # ['DEFINE ANALYZER OVERWRITE `english` TOKENIZERS class,blank FILTERS lowercase,ascii,snowball(english);']
            await SurrealDBConnectionManager.define_analyzer(ENGLISH)  # []

        It reads ``INFO FOR DB`` once (committed state, outside any transaction): a missing analyzer is defined, an
        equal one left as it is. A changed one — or one stored in a definition the ORM cannot read back — is redefined
        with *overwrite*, and since SurrealDB leaves the records indexed before with their old tokens (a search tokenised
        the new way misses them), every index of the database that uses it is rebuilt: ``INFO FOR TABLE`` of every
        table (one request each, only then), then ``DEFINE ANALYZER OVERWRITE`` and one ``REBUILD INDEX`` per index
        using it, sorted by table then index — seconds per thousands of records on SurrealDB 2.x and the embedded
        engine. A warning names the indexes rebuilt (logger ``surreal_orm_lite.search``). Every cached read is dropped.

        With *tx*, a new analyzer — or a redefinition no index uses — joins the transaction. A redefinition with indexes
        to rebuild is refused before any DDL: the servers rebuild an index with the analyzers committed before the
        transaction began, so the rebuild must follow the committed definition. An index ``Model.remove_index()``
        removed earlier with the same *tx* is not to rebuild, although committed state still holds it: once the block
        has removed every index that uses the analyzer, the redefinition joins the transaction, without
        ``REBUILD INDEX``. An index removed then defined again in the block (``define_indexes(tx=…)``), or removed with
        a raw ``tx.add("REMOVE INDEX …")``, which the transaction does not track, still counts. An index
        ``Model.define_indexes()`` defined earlier with the same *tx* counts with the analyzer the block gave it,
        although committed state does not hold it yet, or holds it with another analyzer (issue #329): the redefinition
        of that analyzer is refused before any DDL, and the refusal does not fail the block; an index defined then
        removed in the block no longer counts. The transaction notes the analyzer it defines or redefines:
        ``Model.define_indexes(tx=…)`` then refuses, before any DDL, to define in the block an index that uses it —
        SurrealDB would build it with the committed definition. An analyzer
        :meth:`remove_analyzer` removed earlier with the same *tx* counts as missing, although committed state still
        holds it: it is defined again after its removal.

        :param analyzer: the ``Analyzer`` to define.
        :param overwrite: ``True`` (default) redefines a changed analyzer (``OVERWRITE``) and rebuilds its indexes;
            ``False`` defines a missing one (``IF NOT EXISTS``) and leaves a stored one as it is.
        :param tx: optional transaction the statements are applied with.
        :return: the statements applied — or queued, with a buffered transaction — in the order sent.
        :raises TypeError: *analyzer* is not an ``Analyzer``, *overwrite* not a ``bool`` — before any request.
        :raises SurrealDbAuthenticationError: the session may not read the definitions or define the analyzer.
        :raises SurrealDbError: *tx* belongs to another connection — before any request; *tx* is given and the
            redefinition has indexes to rebuild — before any DDL; the server refused a statement (``Can't apply analyzer
            definition: 'english' -> …``, ``Can't apply index rebuild: …``), naming the analyzer or the index, never
            the statement.
        """
        # Every check comes before the cache write of _define_analyzer(): invalidates("all") checks no transaction.
        check_call_transaction(cls._connection_name or "default", tx, operation="define_analyzer()")
        checked_analyzer(analyzer)
        checked_overwrite(overwrite)
        return await cls._define_analyzer(analyzer, overwrite=overwrite, tx=tx)

    @classmethod
    @_cache.invalidates("all")
    @_routed("current")
    async def _define_analyzer(cls, analyzer: Analyzer, *, overwrite: bool, tx: Transaction | None) -> list[str]:
        """The body of :meth:`define_analyzer`, its transaction and arguments checked: compare, then apply. Every cached
        read is dropped around it — a rebuilt index may serve any table's ``search()``."""
        client = await cls.get_client()
        return await apply_analyzer(client, analyzer, overwrite=overwrite, tx=tx)

    @classmethod
    @_routed("current")
    async def remove_analyzer(cls, analyzer: str, *, missing_ok: bool = True, tx: Transaction | None = None) -> str:
        """Remove the full-text analyzer named *analyzer* from the database and return the statement applied.

        Runs on the current connection (the innermost ``using()`` block's, else the default one)::

            await SurrealDBConnectionManager.remove_analyzer("english")
            # 'REMOVE ANALYZER IF EXISTS `english`;'

        An analyzer an index uses is refused, on every line, with SurrealDB 3.x's own reason: ``Can't apply analyzer
        removal: 'english' -> The analyzer 'english' is in use by index 'post_title' on table 'post' and cannot be
        removed``. SurrealDB 3.x refuses it itself; on SurrealDB 2.x and the embedded engine, which would remove it and
        then refuse every write to that table, the ORM reads the line (``client.version()``), then ``INFO FOR DB`` and
        ``INFO FOR TABLE`` of every table, and refuses it before any DDL. Remove its indexes first
        (``Model.remove_index()``). With *tx*, those reads see the committed state: an index ``Model.remove_index()``
        removed earlier with the same *tx* is left out, although committed state still holds it, so a block that
        removes the last index using the analyzer and then the analyzer commits, as on SurrealDB 3.x, which checks in
        the transaction; an index removed then defined again in the block, or removed with a raw
        ``tx.add("REMOVE INDEX …")``, which the transaction does not track, still counts. On every line, SurrealDB 3.x
        included, an index ``Model.define_indexes()`` defined earlier with the same *tx* counts with the analyzer the
        block gave it, although committed state does not hold it yet, or holds it with another analyzer (issue #329):
        the removal of that analyzer is refused before any DDL — the transaction's note costs no request — and the
        refusal does not fail the block (on 3.x, the server's own refusal used to); an index defined then removed in the
        block no longer counts. The transaction notes the removal: ``Model.define_indexes(tx=…)`` then counts the
        analyzer as missing, although committed state still holds it, and refuses, before any DDL, to define in the
        block an index that uses it — the commit would leave that index without its analyzer, and every write to its
        table refused; :meth:`define_analyzer` with the same *tx* defines it again. No cached read is dropped: a
        removal succeeds only when no index uses the analyzer.

        :param analyzer: the analyzer's name (letters, digits, underscores; not starting with a digit).
        :param missing_ok: ``True`` (default) emits ``REMOVE ANALYZER IF EXISTS …``, so a missing analyzer is not an
            error; ``False`` raises ``SurrealDbNotFoundError`` for it.
        :param tx: optional transaction the statement is applied with.
        :return: the statement applied.
        :raises TypeError: *analyzer* is not a ``str``, *missing_ok* not a ``bool`` — before any request.
        :raises ValueError: *analyzer* is not an identifier — before any request.
        :raises SurrealDbNotFoundError: ``missing_ok=False`` and the database has no such analyzer.
        :raises SurrealDbAuthenticationError: the session may not read the definitions or remove the analyzer.
        :raises SurrealDbError: *tx* belongs to another connection — before any request; an index uses the analyzer;
            any other refusal. In a buffered transaction (*tx* over HTTP, on SurrealDB 2.x or the embedded engine) the
            statement is only queued: a refusal comes back when the block commits, as the transaction's own
            ``SurrealDbError``, never as ``SurrealDbNotFoundError`` or ``SurrealDbAuthenticationError`` —
            ``missing_ok=False`` included.
        """
        check_call_transaction(cls._connection_name or "default", tx, operation="remove_analyzer()")
        statement = remove_analyzer_statement(analyzer, missing_ok)
        client = await cls.get_client()
        return await apply_analyzer_removal(client, analyzer, statement, tx=tx)

    # ------------------------------------------------------------------
    # Live queries (v0.19.0)
    # ------------------------------------------------------------------

    @classmethod
    @_routed("live")
    def subscribe_live(cls, query_uuid: str | UUID) -> LiveIterator:
        """Iterate the raw notification envelopes of a running live query.

        Not a coroutine: call it without ``await`` and iterate the result directly::

            stream = await User.objects().watch().start()
            async for notif in SurrealDBConnectionManager.subscribe_live(stream.live_id):
                print(notif["action"], notif["result"])

        Prefer reading ``stream`` itself: it already buffers every notification, so a second
        reader here is only for fanning one live query out to several consumers, each of which
        must keep reading.

        Buffering starts the moment this is called, not at the first iteration, so a write
        made between the two is still reported. Each envelope is the server's own dict —
        ``action``, ``id``, ``record``, ``result``, plus ``session`` on SurrealDB 3.x — with
        its values left in SDK types (``RecordID``, ``Datetime``). For model instances, use
        :meth:`QuerySet.live`.

        The iteration ends when the live query is killed or the connection is closed, on
        either server line. A read cancelled by a timeout loses nothing, so
        ``asyncio.wait_for(anext(stream), timeout)`` is a safe way to poll; ``aclose()`` stops
        this reader without killing the live query.

        :param query_uuid: the uuid of a running live query, e.g. ``stream.live_id``.
        :raises SurrealDbError: on a non-WebSocket connection (the embedded engine included), or
            if no client is connected on this event loop.
        """
        require_websocket(cls.__url)
        return open_stream(cls._live_client(), query_uuid, owner=cls._connection_name or "default")

    @classmethod
    @_routed("current")
    def _cached_client(cls) -> Any:
        """This event loop's cached client, or ``None`` — never opens a connection."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        return cls.__clients.get(loop)

    @classmethod
    @_routed("current")
    def _live_client(cls) -> Any:
        """The client already cached for this event loop.

        ``subscribe_live()`` is deliberately synchronous so that registration happens before
        the caller's next write, which rules out awaiting ``get_client()``. A live query uuid
        cannot exist without a connection, so requiring the cached one costs nothing and keeps
        the no-await guarantee.
        """
        client = cls._cached_client()
        if client is None:
            raise SurrealDbError(
                "No SurrealDB client is connected on this event loop. Start the live query "
                "first, e.g. `stream = await Model.objects().watch().start()`, then subscribe "
                "to `stream.live_id`."
            )
        return client

    @classmethod
    @_routed("live")
    async def kill(cls, query_uuid: str | UUID) -> None:
        """Stop a live query and end every stream reading it.

        Idempotent: an unknown or already-killed uuid is a no-op, matching the ORM's existing
        treatment of cleanup against a missing target (``delete_table``, ``remove_relation``).

        Never opens a connection. A live query dies with the WebSocket that carried it, so with
        no client cached on this loop there is nothing left to kill: the readers are released
        and the call returns. Reaching for ``get_client()`` here would silently reconnect —
        sign in, replay the session, cache a socket nobody asked for — only to send a KILL the
        new connection could not own, and it would turn the ``__aexit__`` of a ``watch()`` block
        that outlived its connection into a network call.

        Never refused on an embedded URL (``mem://`` …), where no live query can start: a server
        client still cached on this loop — a stream started on a server, stopped after switching
        to the engine — receives the KILL; otherwise the call is the no-op above.

        A KILL caught by a drop — sent as the connection goes down, before the SDK has noticed —
        is not a refusal either: the live query died with the socket, so the call ends as it does
        on a dead client, and raises nothing.

        With the SDK's reconnect on (v0.51.0), a KILL made while the shared client reconnects waits
        for it like any request; once it is back, the server no longer knows the uuid, so the call
        is the no-op above. A KILL caught by the drop never retires that client: the connection
        manager's guard decides what becomes of it.

        :param query_uuid: the uuid of a running live query, e.g. ``stream.live_id``.
        :raises SurrealDbError: if the server refuses the kill for a reason other than an
            unknown uuid. The readers are released anyway, but the uuid is **not** recorded as
            dead — the subscription is still running, so a retry can re-attach to it.
        :raises asyncio.CancelledError: if the calling task is cancelled, even when the SDK
            reports the cancelled request as an ordinary error. The readers are released.
        """
        client = cls._cached_client()
        try:
            # A dropped socket took its live queries with it (the server removes them with the
            # session), so a dead client is as good as none — and sending on it would raise. A
            # receive loop that died on a bad frame leaves the socket open, though, and the server
            # still running them: closing the transport is what ends them then.
            if client is None or is_dead(client):
                # Before any await: a resubscribe woken by the same drop must find the reader gone.
                release_subscribers(query_uuid)
                # A guarded client the SDK gave up on refuses its requests already; the manager replaces it.
                if client is not None and not _client.replays(client):
                    await _client.retire(client, _DROPPED_TEXT, retryable=True)
                mark_killed(query_uuid)
                return
            if not is_embedded_url(cls.__url):
                require_websocket(cls.__url)
            try:
                await client.kill(query_uuid)
            except Exception as exc:
                # Before any await: a resubscribe woken by the same drop must find the reader gone,
                # or it opens a connection for a subscription being torn down. Closing the socket
                # below yields the loop on Python 3.11, where `wait_for` always wraps a Task.
                release_subscribers(query_uuid)
                if cancellation_lost(exc):
                    raise asyncio.CancelledError from exc  # the SDK raised over the caller's cancellation
                if await cls._dropped_under_request(client, exc):
                    # The server never answered: the connection went down with the request in flight. A client the
                    # SDK reconnects behind the guard is not retired (v0.51.0, D20): the guard owns its lifecycle.
                    if not _client.replays(client):
                        await _client.retire(client, _DROPPED_TEXT, retryable=True)
                elif not cls._is_unknown_live_query(exc):
                    raise SurrealDbError(f"Failed to kill live query {query_uuid}: {exc}") from exc
            mark_killed(query_uuid)
        finally:
            # In a `finally` so that every exit — success, failure, cancellation — wakes the
            # readers; nothing else ever would. Idempotent after an early release above, and it
            # also wakes a reader that subscribed to the uuid while this call was awaiting.
            release_subscribers(query_uuid)

    @staticmethod
    async def _dropped_under_request(client: Any, exc: Exception) -> bool:
        """Whether a request on *client* failed with *exc* because its WebSocket dropped.

        Decided on the client, never on the error alone. The SDK reports a request caught by a
        drop as a bare ``KeyError``: its receive loop ends, cancels the pending request and clears
        the pending-request map, so the request's own cleanup finds its id gone (surrealdb 2.0.0)
        — by then the receive task is done. A transport error can surface a moment before that
        loop has ended, so it gets a bounded wait to catch up; anything else is decided at once.
        """
        task = recv_task_of(client)
        if task is None:
            return False
        if not task.done() and is_connection_failure(exc, None):
            await asyncio.wait({task}, timeout=_DROP_SETTLE_TIMEOUT)
        return task.done()

    @staticmethod
    def _is_unknown_live_query(exc: Exception) -> bool:
        """Whether *exc* is the server refusing to kill a live query it does not know.

        Both lines raise ``InternalError`` with different wording — 3.x says ``Cannot execute
        KILL statement using id``, 2.6.x prefixes it with ``There was a problem with the
        database: Can not …`` — so the stable substring is matched rather than the sentence.
        """
        return "KILL statement using id" in str(exc)

    @classmethod
    @_routed("current")
    async def reconnect(cls) -> Any:
        """
        Reconnect to the SurrealDB instance: a new client for this event loop, without a gap.

        On a server URL (v0.51.0) a new client is opened, signed in as the configured user and given the stored
        session, then published in place of the previous one, so the next call uses it at once. The previous client
        is closed once idle: when the ORM requests in progress on it and the interactive transactions other tasks
        opened on it have ended, or after :attr:`_reconnect_drain_timeout` seconds (30), when what still runs is cut
        (``may_have_run=True``). This call returns after that close; cancelled after the swap, the close carries on
        in the background. A transaction of the calling task is not waited for, nor are the requests an application
        makes itself on a client from :meth:`get_client`. To bound this call from inside a transaction, use
        ``asyncio.timeout()``: on Python 3.11 ``asyncio.wait_for()`` runs it in a task of its own. As before, the live streams of this connection on this
        event loop end, and a lost-identity state ends (the next :meth:`get_client` does not raise it).

        When the new client cannot be opened, ``SurrealDbConnectionError`` is raised and the previous client stays in
        use: nothing changed. :meth:`validate_connection` and the setters' ``reconnect=True`` close the previous client
        at once instead, as in v0.50.x.

        On an embedded URL this closes the engine first (:meth:`close_connection`): a ``mem://``
        database starts empty again, and server clients are left as they are.
        :meth:`validate_connection` checks an embedded connection without discarding it.

        :return: the new client.
        :raises SurrealDbConnectionError: the new client could not be opened; the previous one is kept.
        :raises SurrealDbAuthenticationError: the stored session was refused on the new client: it was forgotten, the
            new client runs as the configured user, and the previous one is closed once idle all the same.
        """
        if cls.is_embedded():
            await cls.close_connection()
            return await cls.get_client()
        cls.__prune_dead_loops()
        require_supported_url(cls.__url)
        cls.require_connection()
        # As close_connection() does: the streams end, the configured identity is an explicit choice again.
        close_all_subscribers(owner=cls._connection_name)
        cls._identity_restored()
        await cls._close_embedded()
        loop = asyncio.get_running_loop()
        lock = cls.__open_locks.get(loop)
        if lock is None:
            lock = cls.__open_locks[loop] = asyncio.Lock()
        async with lock:
            previous = cls.__clients.get(loop)
            try:
                client = await cls._connect_for_loop(loop, replacing=previous)
            except SurrealDbConnectionError:
                raise
            except BaseException:
                # A refused stored session: the new client is published at the configured identity.
                if previous is not None and cls.__clients.get(loop) is not previous:
                    cls._retire_replaced(previous, _closed_text("reconnect()"))
                raise
        if previous is None or previous is client:
            return client
        await asyncio.shield(cls._retire_replaced(previous, _closed_text("reconnect()")))
        return client

    @classmethod
    @_routed("current")
    def _retire_replaced(cls, client: Any, reason: str) -> "asyncio.Task[None]":
        """Stop serving *client*, which a new client replaced on this event loop: its cached results and live queries
        dropped now, and closed in the background once idle (:func:`_retire_when_idle`, the transactions of the
        calling task excepted). :return: the task that closes it."""
        _cache.retire_client(client)
        for candidate in (client, getattr(client, "_connection", None)):
            for key in _live_keys(candidate):
                mark_killed(key)
        return _spawn_retire_when_idle(client, reason, timeout=cls._reconnect_drain_timeout)

    @classmethod
    @_routed("current")
    async def _reconnect_now(cls) -> Any:
        """:meth:`reconnect` as in v0.50.x: close this event loop's client at once, then open a new one.

        What :meth:`validate_connection` and the setters' ``reconnect=True`` use: a validation must not wait behind
        another task's transaction, and a client built on superseded settings must not keep serving.
        """
        await cls.close_connection()
        return await cls.get_client()

    @classmethod
    @_routed("current")
    async def validate_connection(cls) -> bool:
        """
        Validate the connection to the SurrealDB instance.

        On a server URL the connection is rebuilt: this event loop's client is closed at once, then a new one opened
        (:meth:`reconnect` as in v0.50.x, without waiting for the requests in progress). On an embedded URL the
        engine is opened if needed and **kept**: a ``mem://`` database is never discarded here, so
        the ``set_*(..., reconnect=True)`` setters keep it too.

        :return: True if the connection is valid, False otherwise — it cannot be opened, the URL is
            one the installed SDK refuses, or the embedded selection cannot be set.
        """
        if cls.is_embedded():
            try:
                await cls.get_client()
                return True
            except SurrealDbConnectionError:
                return False
        try:
            await cls._reconnect_now()
            return True
        except SurrealDbConnectionError:
            return False

    @classmethod
    @_routed("current")
    def get_connection_string(cls) -> str | None:
        """
        Get the connection string for the SurrealDB instance.

        :return: The connection string for the SurrealDB instance.
        """
        return cls.__url

    @classmethod
    @_routed("current")
    def get_connection_kwargs(cls) -> dict[str, str | None]:
        """
        Get the connection kwargs for the SurrealDB instance.

        :return: The connection kwargs for the SurrealDB instance.
        """
        return {
            "url": cls.__url,
            "user": cls.__user,
            "namespace": cls.__namespace,
            "database": cls.__database,
        }

    @classmethod
    @_routed("current")
    async def set_url(cls, url: str, reconnect: bool = False) -> bool:
        """
        Set the URL for the SurrealDB instance.

        :param url: The URL of the SurrealDB instance.
        """

        if not cls.is_connection_set():
            raise ValueError("You can't change the URL when the others setting are not already set.")

        cls.__url = url
        cls._bump_settings_epoch()

        if reconnect and not await cls.validate_connection():  # pragma: no cover
            cls.__url = None
            cls._bump_settings_epoch()
            return False

        return True

    @classmethod
    @_routed("current")
    async def set_user(cls, user: str, reconnect: bool = False) -> bool:
        """
        Set the username for authentication.

        :param user: The username for authentication.
        """

        if not cls.is_connection_set():
            raise ValueError("You can't change the User when the others setting are not already set.")

        cls.__user = user
        cls._bump_settings_epoch()

        if reconnect and not await cls.validate_connection():  # pragma: no cover
            cls.__user = None
            cls._bump_settings_epoch()
            return False

        return True

    @classmethod
    @_routed("current")
    async def set_password(cls, password: str, reconnect: bool = False) -> bool:
        """
        Set the password for authentication.

        :param password: The password for authentication.
        """

        if not cls.is_connection_set():
            raise ValueError("You can't change the password when the others setting are not already set.")

        cls.__password = password
        cls._bump_settings_epoch()

        if reconnect and not await cls.validate_connection():  # pragma: no cover
            cls.__password = None
            cls._bump_settings_epoch()
            return False

        return True

    @classmethod
    @_routed("current")
    async def set_namespace(cls, namespace: str, reconnect: bool = False) -> bool:
        """
        Set the namespace to use.

        On an embedded URL, a value different from the current one also **ends the stored session**:
        a token belongs to the namespace and database it was issued for, and the next call resets the
        engine's shared session to the in-process owner on the new selection (:meth:`get_client`).
        On a server URL the stored session is kept, as before.

        :param namespace: The namespace to use.
        """

        if not cls.is_connection_set():
            raise ValueError("You can't change the namespace when the others setting are not already set.")

        if is_embedded_url(cls.__url) and namespace != cls.__namespace:
            cls.clear_session()
        cls.__namespace = namespace
        cls._bump_settings_epoch()

        if reconnect and not await cls.validate_connection():  # pragma: no cover
            cls.__namespace = None
            cls._bump_settings_epoch()
            return False

        return True

    @classmethod
    @_routed("current")
    async def set_database(cls, database: str, reconnect: bool = False) -> bool:
        """
        Set the database to use.

        On an embedded URL, a value different from the current one also **ends the stored session**
        (see :meth:`set_namespace`). On a server URL the stored session is kept, as before.

        :param database: The database to use.
        """
        if not cls.is_connection_set():
            raise ValueError("You can't change the database when the others setting are not already set.")

        if is_embedded_url(cls.__url) and database != cls.__database:
            cls.clear_session()
        cls.__database = database
        cls._bump_settings_epoch()

        if reconnect and not await cls.validate_connection():  # pragma: no cover
            cls.__database = None
            cls._bump_settings_epoch()
            return False

        return True

    @classmethod
    @_routed("current")
    def get_url(cls) -> str | None:
        """
        Get the URL of the SurrealDB instance.

        :return: The URL of the SurrealDB instance.
        """
        return cls.__url

    @classmethod
    @_routed("current")
    def get_user(cls) -> str | None:
        """
        Get the username for authentication.

        :return: The username for authentication.
        """
        return cls.__user

    @classmethod
    @_routed("current")
    def get_namespace(cls) -> str | None:
        """
        Get the namespace to use.

        :return: The namespace to use.
        """
        return cls.__namespace

    @classmethod
    @_routed("current")
    def get_database(cls) -> str | None:
        """
        Get the database to use.

        :return: The database to use.
        """
        return cls.__database

    @classmethod
    @_routed("current")
    def is_password_set(cls) -> bool:
        """
        Check if the password is set.

        :return: True if the password is set, False otherwise.
        """
        return cls.__password is not None

    @classmethod
    @_routed("current")
    def is_connected(cls) -> bool:
        """
        Check whether a connection to the SurrealDB instance is established.

        Connections are per event loop (issue #163), so "connected" is answered for the loop
        asking: inside a running loop this reports *that* loop's client, and outside one it
        reports whether any loop still holds a client.

        The embedded engine's client belongs to the whole process: while it is open, this is
        true from every loop, and outside any loop. A loop's server client counts too, even
        while an embedded URL is configured: after :meth:`close_connection` on the engine, this
        stays true on a loop that keeps one.

        :return: True if the connection is established, False otherwise.
        """
        cls.__prune_dead_loops()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return len(cls.__clients) > 0 or cls.__embedded_client is not None

        return cls.__clients.get(loop) is not None or cls.__embedded_client is not None


def _check_resilience(reconnect: Any, renew_access: Any) -> None:
    """Refuse a *reconnect* that is not ``True``, ``False`` or a :class:`ReconnectPolicy`, and a *renew_access* that
    is not a ``bool`` (v0.51.0), before anything is stored.

    :raises TypeError: either has another type.
    """
    if not isinstance(reconnect, bool | ReconnectPolicy):
        raise TypeError(f"reconnect must be True, False or a ReconnectPolicy, not {type(reconnect).__name__}.")
    if not isinstance(renew_access, bool):
        raise TypeError(f"renew_access must be True or False, not {type(renew_access).__name__}.")


def _new_connection_class(name: str) -> type[SurrealDBConnectionManager]:
    """A new connection class for *name*: a subclass of the router with a fresh value of every state attribute."""
    namespace: dict[str, Any] = {f"_SurrealDBConnectionManager__{key}": factory() for key, factory in _STATE}
    namespace["_connection_name"] = name
    namespace["__module__"] = __name__
    return cast(
        type[SurrealDBConnectionManager],
        type(f"SurrealDBConnectionManager[{name!r}]", (SurrealDBConnectionManager,), namespace),
    )


#: Why a client whose connection dropped refuses its requests (v0.50.0, ``_client.refuse``).
_DROPPED_TEXT = (
    "This SurrealDB connection dropped; the ORM does not reopen it. Get a new client with "
    "SurrealDBConnectionManager.get_client()."
)
#: What the requests that waited for a reconnect raise when the server refused the stored session (v0.51.0).
_STORED_REFUSED_TEXT = "The stored session was refused when the connection came back; it was forgotten. Sign in again."
#: Why a shared HTTP client the server refused (401) refuses its requests once the manager replaced it (v0.51.0).
_REPLACED_TEXT = (
    "This SurrealDB connection was replaced after the server refused its credentials. "
    "Get a new client with SurrealDBConnectionManager.get_client()."
)
#: What the requests waiting for a replacement client get when the task opening it was cancelled (v0.51.0).
_REPLACEMENT_INTERRUPTED = "The replacement of a refused SurrealDB connection was interrupted; retry the request."


def _dropped_error() -> SurrealDbConnectionError:
    """The retryable drop error of a request that was not sent (v0.51.0)."""
    error = SurrealDbConnectionError(_DROPPED_TEXT)
    error.retryable = True
    error.may_have_run = False
    return error


def _restore_dropped() -> SurrealDbConnectionError:
    """The retryable error of a stored session that could not be put back on a new client (the connection failed,
    or another identity was stored meanwhile): the session is kept, and the next call replays what is stored then."""
    error = SurrealDbConnectionError("The connection dropped while restoring the session.")
    error.retryable = True
    return error


#: Why the client of an event loop that is closed refuses its requests.
_CLOSED_LOOP_TEXT = (
    "This SurrealDB connection belonged to an event loop that is closed. Get a new client with "
    "SurrealDBConnectionManager.get_client()."
)
#: The temporary owner user of an in-memory embedded engine (v0.50.0, spec §5.7): SDK 3.0's ``invalidate()`` leaves the
#: engine's session anonymous and denied, and no root user exists to sign back in, so before the first identity
#: exchange on the owner session the ORM defines this user, signs back in with it to return to the owner, then removes
#: it. The name is reserved on in-memory embedded engines.
_OWNER_USER: Final = "__surreal_orm_lite_owner"
#: The shape of its secret (``secrets.token_urlsafe(32)``), checked before the secret is inlined: the statement takes a
#: literal password only (a ``$param`` is a parse error).
_OWNER_SECRET: Final = re.compile(r"[A-Za-z0-9_-]{43}")
#: The fixed texts of the owner user's errors: they never quote a statement, an SDK error or the secret.
_OWNER_DEFINE_FAILED: Final = (
    "The embedded engine could not define its temporary owner user (a user named __surreal_orm_lite_owner already "
    "exists, or the engine refused it); the session was not changed."
)
_OWNER_SIGNIN_FAILED: Final = "The embedded engine could not sign back in as its temporary owner user."
_OWNER_REMOVE_FAILED: Final = "The embedded engine could not remove its temporary owner user."

#: Why the client of ``ephemeral_client()`` refuses its requests once its block ended.
_EPHEMERAL_CLOSED_TEXT = "This SurrealDB client was closed when its ephemeral_client() block ended."


def _closed_text(by: str) -> str:
    """Why a client closed by *by* (``close_connection()`` …) refuses its requests."""
    return f"This SurrealDB connection was closed by {by}. Get a new client with SurrealDBConnectionManager.get_client()."


def _settings_retired_text(name: str | None) -> str:
    """Why a client of connection *name*'s previous settings refuses its requests."""
    return (
        f"Connection {name!r} was removed or registered again with other settings; this client of the old settings "
        "was closed. Get a new client with SurrealDBConnectionManager.get_client()."
    )


def _owner_error(text: str) -> SurrealDbConnectionError:
    """A not-retryable ``SurrealDbConnectionError`` with one of the owner user's fixed texts (spec §5.7, C6). The caller
    raises it ``from None`` outside any ``except`` block, so it has neither ``__cause__`` nor ``__context__``."""
    error = SurrealDbConnectionError(text)
    error.retryable = False
    return error


def _not_adopted(
    exc: Exception, client: Any, operation: str, tokens: AuthTokens
) -> SurrealDbAuthenticationError | SurrealDbConnectionError:
    """The error of a ``signin()``/``signup()`` whose exchange obtained *tokens* but whose shared *client* could not
    take the access token (*exc*): a ``SurrealDbConnectionError`` when the connection was the problem (its
    ``retryable`` and ``may_have_run`` as *exc*'s), otherwise a ``SurrealDbAuthenticationError``. Either carries
    *tokens* on ``error.tokens``, never in its message: the caller can still use them, and for a ``signup()`` the
    record exists already."""
    error: SurrealDbAuthenticationError | SurrealDbConnectionError
    if isinstance(exc, SurrealDbConnectionError):
        error = SurrealDbConnectionError(f"{operation} succeeded but the connection could not be authenticated: {exc}")
        error.retryable, error.may_have_run = exc.retryable, exc.may_have_run
    elif isinstance(exc, TransportError | UnexpectedResponseError):
        error = _client.connection_error(exc)
    elif is_dead(client):
        error = SurrealDbConnectionError(f"{operation} succeeded but the connection was lost: {exc}")
    else:
        error = wrap_auth_error(exc, f"{operation} (authenticating the connection with the new token)")
    error.tokens = tokens
    return error


def _new_sdk_client(
    url: str,
    *,
    embedded: bool,
    auth: Callable[[], Awaitable[Any]] | None = None,
    renew_access: bool = False,
    reconnect: ReconnectPolicy | None = None,
) -> Any:
    """A new SDK 3.0 client for *url*, not connected (v0.50.0).

    The embedded engine takes the URL only. A server client is built with:

    - the SDK's reconnect with *reconnect*'s options for a shared WebSocket client of a connection whose
      ``reconnect`` is on (v0.51.0, behind the manager's guard), else ``reconnect=False``: the ORM replaces a dropped
      client itself and replays its session (v0.21.0).
    - ``streaming=False``: one buffered answer per request on every server line (2.x and 3.1 never stream).
    - ``renew_access=False``: the SDK never spends a refresh token the ORM stored (they are single use) — the
      application's ``signin(refresh=…)`` and the reconnect replay keep working.
    - ``timeout=None`` on WebSocket: no client deadline, as with SDK 2.0 (a long migration, index build or query is not
      cut); a dead peer is still detected by the SDK's pings. HTTP keeps SDK 2.0's 30-second deadline per request
      (measured, SDK 2.0.0): ``_HTTP_TIMEOUT``.

    A shared client of a connection (v0.51.0) is given *auth*, the configured user's credentials
    (:func:`_configured_provider`), and the connection's *renew_access*: the SDK signs it in and renews that identity.
    No shared client holds a refresh token (the sign-in exchange runs on a client of its own), so the SDK never spends
    the stored one. An anonymous client is built without *auth* and with ``renew_access=False``, as in v0.50.0.
    """
    if embedded:
        return AsyncSurreal(url)
    timeout = _HTTP_TIMEOUT if url.startswith(("http://", "https://")) else None
    options: dict[str, Any] = {} if auth is None else {"auth": auth}
    sdk_reconnect: Any = False if reconnect is None else reconnect.to_sdk()
    return AsyncSurreal(url, reconnect=sdk_reconnect, streaming=False, renew_access=renew_access, timeout=timeout, **options)


def _renews_sessions(client: Any) -> bool:
    """Whether the server of *client* renews a session with a refresh token (SurrealDB 3.x); assumed when the SDK
    cannot tell yet: the renewal then fails on its own on 2.x, before anything is sent."""
    probe = getattr(client, "is_feature_supported", None)
    if probe is None:
        return True
    try:
        return bool(probe(Features.REFRESH_TOKENS))
    except Exception:
        return True


def _same_identity(first: str, second: str) -> bool:
    """Whether the tokens *first* and *second* stand for the same identity (:func:`~.resilience.identity_key`): a
    renewed token of the same user, access method, namespace and database does."""
    return key_hash(identity_key(first)) == key_hash(identity_key(second))


def _put_back(client: Any, access: str, previous: str | None) -> None:
    """Give *client* back its *previous* token while it still carries *access*, the one the caller put on it: the
    SDK's HTTP client stamps the token before sending, so an identity call that failed, or that another identity call
    overtook, leaves it there. A token another call set since stays."""
    with contextlib.suppress(Exception):
        if getattr(client, "token", None) == access:
            client.token = previous


def _reconnect_policy(setting: bool | ReconnectPolicy) -> ReconnectPolicy | None:
    """The policy a connection's ``reconnect`` setting stands for: ``True`` is the default policy, ``False`` none."""
    if isinstance(setting, ReconnectPolicy):
        return setting
    return ReconnectPolicy() if setting else None


def _configured_provider(
    user: str, password: str, *, declines: Callable[[], bool] | None = None
) -> Callable[[], Awaitable[Any]]:
    """The ``auth=`` of a shared client (v0.51.0): a coroutine function returning the configured user's sign-in
    credentials, which the SDK calls each time it signs the client in (when it connects, and to renew its token).

    A function rather than the credentials themselves, so that every sign-in is a fresh one. The closure is the one
    place the client keeps the credentials; its ``repr`` is the function's and holds no password.

    :param declines: asked before the credentials are given: when it answers ``True`` (a client that carries another
        identity the manager put on it, or is being given one: ``_client.ClientState.declines_configured``), they are
        not given and nothing is signed in.
    :raises SurrealDbConnectionError: the credentials were declined (``_client.configured_signin_declined``): retryable,
        nothing sent.
    """
    credentials: dict[str, Any] = _encoding.encode({"username": user, "password": password})

    async def configured_credentials() -> Any:
        if declines is not None and declines():
            raise _client.configured_signin_declined()
        return dict(credentials)  # a copy: nothing the SDK does to it reaches the next sign-in

    return configured_credentials


#: The deadline of one HTTP request, in seconds: SDK 2.0.0's (``aiohttp.ClientTimeout(total=30)``), kept.
_HTTP_TIMEOUT: Final = 30.0


def _live_keys(candidate: Any) -> list[str]:
    """The live-query uuids *candidate* (an SDK client, or ``None``) has queues for."""
    queues = getattr(candidate, "live_queues", None)
    return list(queues) if isinstance(queues, dict) else []


def _spawn_retire(client: Any, reason: str) -> None:
    """Retire *client* (``_client.retire``) in the background on the running loop — the loop the client belongs to —
    kept in ``_BACKGROUND`` until done (:meth:`SurrealDBConnectionManager._retire_server_clients`)."""
    closing = asyncio.get_running_loop().create_task(_client.retire(client, reason))
    _BACKGROUND.add(closing)
    closing.add_done_callback(_BACKGROUND.discard)


async def _retire_when_idle(
    client: Any, reason: str, *, caller: asyncio.Task[Any] | None = None, timeout: float | None = None
) -> None:
    """Retire *client* (``_client.retire``, not retryable, *reason*) once no ORM request is in progress on it and
    every interactive transaction open on it ended, those of the task *caller* excepted, or after *timeout* seconds
    (by default :attr:`SurrealDBConnectionManager._reconnect_drain_timeout`): what is still in progress then is cut."""
    wait = SurrealDBConnectionManager._reconnect_drain_timeout if timeout is None else timeout
    await _client.wait_idle(client, wait, caller=caller)
    await _client.retire(client, reason)


def _spawn_retire_when_idle(client: Any, reason: str, *, timeout: float | None = None) -> "asyncio.Task[None]":
    """:func:`_retire_when_idle` in the background on the running loop, kept in ``_BACKGROUND`` until done; the
    transactions of the calling task are not waited for. :return: its task."""
    caller = asyncio.current_task()
    closing = asyncio.get_running_loop().create_task(_retire_when_idle(client, reason, caller=caller, timeout=timeout))
    _BACKGROUND.add(closing)
    closing.add_done_callback(_BACKGROUND.discard)
    return closing


async def _close_quietly(client: Any) -> None:
    """Close a client nobody will use, whatever its ``close()`` raises: a background task must not end with an
    exception nobody retrieves."""
    with contextlib.suppress(Exception):
        await client.close()


def _opening_retired_text(name: str | None) -> str:
    """The message when a client finished opening on settings connection *name* no longer serves (it was removed or
    registered again with other settings meanwhile), and was closed unused."""
    return (
        f"Connection {name!r} was removed or registered again with other settings while a client was opening on the "
        "old ones; that client was closed unused. Retry the call."
    )


def _transaction_retired_text(name: str | None) -> str:
    """Why a transaction whose connection was removed or registered again with other settings committed
    nothing — the error of a committing exit, and the note added to a body's own exception."""
    return (
        f"Connection {name!r} was removed or registered again with other settings while this transaction was open "
        "on it; the transaction was cancelled and nothing was committed. Open it again."
    )


def _claim_store(url: str | None, connection: type[SurrealDBConnectionManager]) -> str | None:
    """Claim the on-disk store of the embedded *url* for the connection class *connection*, before its engine opens
    (v0.29.0).

    Claims belong to connection **classes**, not names: a name removed and registered again is a new class, refused
    while the old one still has the store open — the old class's close must not release the new one's claim either.

    :return: the store's key when this call claimed it; ``None`` for an in-memory or server URL, or a store
        *connection* already holds (a connection may open its own store again: an ``embedded_database()`` block on
        its path).
    :raises SurrealDbConnectionError: another connection of the process has that store open; never retryable.
    """
    key = store_key(url)
    if key is None:
        return None
    with _STORE_LOCK:
        holder = _STORE_CLAIMS.get(key)
        if holder is None:
            _STORE_CLAIMS[key] = connection
            return key
    if holder is connection:
        return None
    name, holding = connection._connection_name, holder._connection_name
    error = SurrealDbConnectionError(
        f"Connection {name!r} cannot open {url!r}: connection {holding!r} already has that store open in this "
        f"process, and two in-process engines on one store miss each other's writes. Use one connection for the "
        f"store, or close {holding!r} first."
    )
    error.retryable = False
    raise error


def _release_store(key: str | None, connection: type[SurrealDBConnectionManager]) -> None:
    """Release the store *key* when the connection class *connection* holds it: a claim is released only by its
    holder."""
    if key is None:
        return
    with _STORE_LOCK:
        if _STORE_CLAIMS.get(key) is connection:
            del _STORE_CLAIMS[key]


def _reclaim_store(key: str | None, connection: type[SurrealDBConnectionManager]) -> None:
    """Claim the store *key* for the connection class *connection* again when nobody holds it: an engine that kept
    it open while detached (``embedded_database()``) comes back into its connection's slot."""
    if key is None:
        return
    with _STORE_LOCK:
        _STORE_CLAIMS.setdefault(key, connection)


def _unregister_block(name: str, connection: type[SurrealDBConnectionManager]) -> None:
    """Unregister the connection an ``embedded_database()`` block registered for itself
    (:meth:`SurrealDBConnectionManager._register_for_block`) — unless *name* was removed or registered again
    meanwhile."""
    with _REGISTRY_LOCK:
        if _REGISTRY.get(name) is connection:
            del _REGISTRY[name]


#: The registered connections, by name, in registration order. The default connection is created at import and is
#: never unregistered.
_REGISTRY: dict[str, type[SurrealDBConnectionManager]] = {"default": _new_connection_class("default")}

# Lock discipline. _REGISTRY_LOCK and _STORE_LOCK are non-reentrant threading.Locks, each held only around one
# read-modify-write of its dict (a get-or-create, a pop; a claim, a release), never while a method of a connection
# class runs (routed or not), never across an await. The routing paths (_route(), _manager_for() and the
# "every"/"live" policies) never take them: they read _REGISTRY with one dict lookup, or iterate a snapshot of it.
_REGISTRY_LOCK = threading.Lock()

#: The on-disk embedded stores open in this process (v0.29.0): store key (:func:`~surreal_orm_lite.embedded.store_key`)
#: → the connection class whose engine has it open — the class, not its name: a name registered again is another
#: connection. Two in-process engines on one store miss each other's writes, so a second connection is refused
#: until the first one closes its engine.
_STORE_CLAIMS: dict[str, type[SurrealDBConnectionManager]] = {}
_STORE_LOCK = threading.Lock()

#: The connection name a ``using()`` block sets for the code running inside it; ``None`` outside any block.
_ACTIVE: ContextVar[str | None] = ContextVar("surreal_orm_lite_connection", default=None)
