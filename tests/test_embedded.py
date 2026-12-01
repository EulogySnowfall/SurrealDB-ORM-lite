"""The official SDK's in-process SurrealDB engine (v0.25.0): ``mem://``, ``surrealkv://<path>`` and the
other schemes the SDK routes to it.

Unit tests first (URL classification, error texts: no engine, no server); the classes that open an engine
or a server are suffixed ``E2E``. Most E2E classes need no server at all: the engine runs in-process.
"""

import ast
import asyncio
import contextlib
import enum
import inspect
import logging
import re
import sys
import types
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlparse

import pytest
import surrealdb
from surrealdb import RecordID
from surrealdb.connections.async_embedded import AsyncEmbeddedSurrealConnection

from surreal_orm_lite import (
    Analyzer,
    AuthenticatedUserMixin,
    AuthResult,
    AuthTokens,
    Avg,
    BaseSurrealEdge,
    BaseSurrealModel,
    BoundExcluded,
    BoundIncluded,
    Computed,
    Count,
    GeoDistance,
    GeometryPoint,
    Index,
    PointField,
    Range,
    SchemaMode,
    SurrealConfigDict,
    SurrealDBConnectionManager,
    SurrealFunc,
    _client,
    _sdk,
    computed,
    connection_manager,
    decoding,
    retry_on_conflict,
)
from surreal_orm_lite import embedded as embedded_module
from surreal_orm_lite.embedded import (
    is_embedded_url,
    require_supported_url,
    url_kind,
)
from surreal_orm_lite.enum import LiveAction
from surreal_orm_lite.exceptions import SurrealDbAuthenticationError, SurrealDbConnectionError, SurrealDbError
from surreal_orm_lite.live import require_websocket
from surreal_orm_lite.schema import Event
from surreal_orm_lite.testing import embedded_database
from surreal_orm_lite.transaction import BufferedTransaction
from tests._clock import now as _now
from tests._readme_tables import EMBEDDED_BEHAVIOUR as _EMBEDDED_BEHAVIOUR
from tests._readme_tables import assert_embedded_rows, assert_guide_sections, assert_manual_order, release
from tests._readme_tables import cells as _cells
from tests._readme_tables import doc_part as _doc_part
from tests._readme_tables import normalised as _normalised
from tests._readme_tables import readme as _readme
from tests._readme_tables import subsection as _subsection
from tests._readme_tables import table_rows as _table_rows
from tests._readme_tables import tables as _tables
from tests.conftest import _REWRITE_MODULES, _ws_url, default_connection_class, orm_client

_T = TypeVar("_T")


def _embedded_engine_available() -> bool:
    """Whether the installed SDK ships its in-process engine.

    Always true with SDK 2.0.0 (the engine is in its base wheel); SDK 3.0 moves it to the optional
    ``surrealdb[embedded]`` extra (#205), and without it ``AsyncSurreal("mem://")`` raises.
    """
    try:
        surrealdb.AsyncSurreal("mem://")
    except Exception:
        return False
    return True


pytestmark = pytest.mark.skipif(not _embedded_engine_available(), reason="the installed surrealdb SDK has no embedded engine")

#: The URL schemes of the SDK's own parser (spec M31). The scheme guard below pins them.
_SDK_SCHEMES = {"http", "https", "ws", "wss", "mem", "memory", "file", "surrealkv", "surrealkv+versioned"}

_EMBEDDED_URLS = [
    "mem://",
    "memory://",
    "memory",
    "mem://x",
    "surrealkv:///tmp/x",
    "surrealkv+versioned:///tmp/x",
    "file:///tmp/x",
    "surrealkv://relative",
]
_SERVER_URLS = ["ws://h:1/rpc", "wss://h", "http://h:8000", "https://h"]
_REFUSED_URLS = ["rocksdb:///x", "not a url", "htp://h"]


def _count_constructions(monkeypatch: pytest.MonkeyPatch, *, refuse_servers: bool = False) -> list[str]:
    """Record the URL of every SDK client the connection manager constructs, then construct it as usual.

    With *refuse_servers*, a server URL is refused at once (``ConnectionRefusedError``), as by a host with nothing
    listening: a test that only checks which URL is served does not wait for a connection timeout.
    """
    calls: list[str] = []
    real = connection_manager.AsyncSurreal

    def recording(url: str, *args: Any, **kwargs: Any) -> Any:
        calls.append(url)
        if refuse_servers and not is_embedded_url(url):
            raise ConnectionRefusedError(url)
        return real(url, *args, **kwargs)

    monkeypatch.setattr(connection_manager, "AsyncSurreal", recording)
    return calls


#: One recorded call of an embedded client's method: ``(method, id(client), args, kwargs)``.
_Call = tuple[str, int, tuple[Any, ...], dict[str, Any]]


def _record_calls(monkeypatch: pytest.MonkeyPatch, *methods: str) -> list[_Call]:
    """Record the calls of the SDK embedded client's *methods*, then run them as usual.

    Patched on the class, and recording ``id(client)`` rather than the client: an instance attribute
    wrapping a bound method would make the client reference itself, so ``del client`` would no longer
    end its engine (the closed-client rule of spec §5.2.4).
    """
    calls: list[_Call] = []
    for name in methods:
        real = getattr(AsyncEmbeddedSurrealConnection, name)

        def recording(real: Any = real, name: str = name) -> Any:
            async def method(self: Any, *args: Any, **kwargs: Any) -> Any:
                calls.append((name, id(self), args, kwargs))
                return await real(self, *args, **kwargs)

            return method

        monkeypatch.setattr(AsyncEmbeddedSurrealConnection, name, recording())
    return calls


def _calls_of(calls: list[_Call], client: Any, *methods: str) -> list[tuple[str, tuple[Any, ...]]]:
    """``(method, args)`` of the recorded calls made on *client* (all methods when none is named)."""
    return [(name, args) for name, owner, args, _ in calls if owner == id(client) and (not methods or name in methods)]


def _failing(monkeypatch: pytest.MonkeyPatch, method: str) -> list[bool]:
    """Make the embedded client's *method* raise ``RuntimeError("boom")`` while ``switch[0]`` is true."""
    switch = [True]
    real = getattr(AsyncEmbeddedSurrealConnection, method)

    async def maybe_failing(self: Any, *args: Any, **kwargs: Any) -> Any:
        if switch[0]:
            raise RuntimeError("boom")
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(AsyncEmbeddedSurrealConnection, method, maybe_failing)
    return switch


@contextlib.asynccontextmanager
async def embedded(
    url: str = "mem://",
    *,
    namespace: str = "t",
    database: str = "t",
    user: str | None = None,
    password: str | None = None,
) -> AsyncIterator[Any]:
    """Configure *url* (without credentials unless given: they are never sent), yield the slot's client, and
    unset everything afterwards.

    A test that reopens a ``surrealkv://`` path drops its ``as client`` binding first (``del client``).
    """
    SurrealDBConnectionManager.set_connection(url=url, user=user, password=password, namespace=namespace, database=database)
    try:
        yield await SurrealDBConnectionManager.get_client()
    finally:
        await SurrealDBConnectionManager.unset_connection()


async def _in_new_loop(fn: Callable[[], Coroutine[Any, Any, _T]]) -> _T:
    """Run ``fn()`` in a new event loop on another thread, without blocking the test's loop."""
    return await asyncio.to_thread(lambda: asyncio.run(fn()))


def _signatures() -> dict[tuple[str | None, str | None, str | None, str], tuple[str, ...]]:
    """The manager's stored-function signature cache (white box)."""
    cache: dict[tuple[str | None, str | None, str | None, str], tuple[str, ...]]
    cache = default_connection_class()._SurrealDBConnectionManager__function_signatures  # type: ignore[attr-defined]
    return cache


def _slot_client() -> Any:
    """The manager's embedded slot (white box): its client, or ``None``."""
    return getattr(default_connection_class(), "_SurrealDBConnectionManager__embedded_client", None)


def _mark_selection_stale() -> None:
    """White box: what a failed selection reset leaves behind."""
    default_connection_class()._SurrealDBConnectionManager__embedded_selection = None  # type: ignore[attr-defined]


#: A record access and its table, on the database ``t`` of the engine (spec AC-4).
_ACCOUNT_DDL = (
    "DEFINE ACCESS account ON DATABASE TYPE RECORD "
    "SIGNUP (CREATE user SET email = $email, pass = crypto::argon2::generate($pass)) "
    "SIGNIN (SELECT * FROM user WHERE email = $email AND crypto::argon2::compare(pass, $pass)) "
    "DURATION FOR SESSION 1h; "
    "DEFINE TABLE user SCHEMALESS PERMISSIONS FOR select, update, delete WHERE id = $auth.id;"
)
_ACCOUNT = {"email": "a@x", "pass": "p"}

#: A record access and its table on the slot server's ``ns``/``db``: an identity to sign in with ``store=False``.
_SERVER_ACCOUNT_ACCESS = "emb_srv_account"
_SERVER_ACCOUNT_TABLE = "emb_srv_user"
_SERVER_ACCOUNT_DDL = (
    f"DEFINE ACCESS OVERWRITE {_SERVER_ACCOUNT_ACCESS} ON DATABASE TYPE RECORD "
    f"SIGNUP (CREATE {_SERVER_ACCOUNT_TABLE} SET email = $email, pass = crypto::argon2::generate($pass)) "
    f"SIGNIN (SELECT * FROM {_SERVER_ACCOUNT_TABLE} WHERE email = $email AND crypto::argon2::compare(pass, $pass)) "
    "DURATION FOR SESSION 1h; "
    f"DEFINE TABLE OVERWRITE {_SERVER_ACCOUNT_TABLE} SCHEMALESS PERMISSIONS FOR select WHERE id = $auth.id;"
)


class Person(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="person")

    id: str | None = None
    name: str
    age: int = 0


@pytest.fixture
def _fresh_url_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """``url_kind`` is cached: a test that fakes the SDK's parser starts and ends with an empty cache.

    Teardown order (#282): conftest's async autouse fixtures are torn down after this one and before the test's
    ``monkeypatch`` is undone, and their ``close_connection()`` classifies the configured URL. So the fake parser is
    undone first, then the cache is cleared; the other way round, a ``mem://`` left configured by an earlier test was
    cached as ``"server"`` for the rest of the session.
    """
    url_kind.cache_clear()
    yield
    monkeypatch.undo()
    url_kind.cache_clear()


class TestEmbeddedUrl:
    """AC-1, AC-2: the SDK's own parser decides what is embedded; the ORM keeps no list of embedded schemes."""

    @pytest.mark.parametrize("url", _EMBEDDED_URLS)
    def test_embedded_urls(self, url: str) -> None:
        assert is_embedded_url(url) is True

    @pytest.mark.parametrize("url", [*_SERVER_URLS, "rocksdb:///x", "", None, "not a url"])
    def test_not_embedded_urls(self, url: str | None) -> None:
        assert is_embedded_url(url) is False

    def test_url_kind(self) -> None:
        for url in _SERVER_URLS:
            assert url_kind(url) == "server", url
        for url in _EMBEDDED_URLS:
            assert url_kind(url) == "embedded", url
        for url in _REFUSED_URLS:
            assert url_kind(url) == "refused", url

    @pytest.mark.usefixtures("_fresh_url_cache")
    def test_a_scheme_the_sdk_adds_is_embedded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """#233: once a released SDK lists ``rocksdb``, the ORM treats it as embedded with no change."""
        fake_scheme = enum.Enum(
            "FakeScheme",
            {"HTTP": "http", "HTTPS": "https", "WS": "ws", "WSS": "wss", "MEM": "mem", "ROCKSDB": "rocksdb"},
        )

        class FakeUrl:
            def __init__(self, url: str) -> None:
                self.scheme = fake_scheme(urlparse(url).scheme)

        monkeypatch.setattr(embedded_module, "SdkUrlScheme", fake_scheme)
        monkeypatch.setattr(embedded_module, "SdkUrl", FakeUrl)
        assert is_embedded_url("rocksdb:///x")
        assert not is_embedded_url("ws://h")
        assert url_kind("ws://h") == "server"

    @pytest.mark.usefixtures("_fresh_url_cache")
    def test_a_scheme_of_another_type_is_a_server_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A parser answer the ORM does not recognise keeps the v0.24.1 (server) code path."""

        class OddUrl:
            def __init__(self, url: str) -> None:
                self.scheme = urlparse(url).scheme

        monkeypatch.setattr(embedded_module, "SdkUrl", OddUrl)
        assert url_kind("mem://") == "server"
        assert not is_embedded_url("mem://")

    def test_scheme_guard(self) -> None:
        """Spec D10: a new SDK scheme fails here until the classification is reviewed."""
        assert {s.value for s in _sdk.SdkUrlScheme} == _SDK_SCHEMES, (
            "the surrealdb SDK changed its URL schemes: review embedded.url_kind (spec D10) — a new network "
            "scheme would be classified as embedded; rocksdb (#233) needs tests and docs"
        )

    @pytest.mark.parametrize("url", [None, "", "mem://", "ws://h/rpc", "surrealkv:///tmp/x"])
    def test_require_supported_url_accepts(self, url: str | None) -> None:
        assert require_supported_url(url) is None

    def test_require_supported_url_refuses_rocksdb(self) -> None:
        """E11: the SDK's own refusal, relayed, naming #233; never retried."""
        with pytest.raises(SurrealDbConnectionError) as info:
            require_supported_url("rocksdb:///x")
        exc = info.value
        text = str(exc)
        assert "cannot open" in text
        assert "issues/233" in text
        assert exc.__cause__ is not None
        assert str(exc.__cause__) in text
        assert getattr(exc, "retryable", None) is False
        schemes = ", ".join(sorted(_SDK_SCHEMES))
        assert text == (
            f"The installed surrealdb SDK cannot open 'rocksdb:///x': {exc.__cause__}. The URL schemes it "
            f"accepts are: {schemes}. Embedded RocksDB (rocksdb://) is not supported by the official SDK yet: "
            "see https://github.com/EulogySnowfall/SurrealDB-ORM-lite/issues/233."
        )

    @pytest.mark.parametrize("url", ["htp://h", "not a url", "rocksdb://[x"])
    def test_require_supported_url_refuses_others_without_the_rocksdb_hint(self, url: str) -> None:
        """E11 without the #233 hint (``rocksdb://[x``: the URL itself cannot be split, so no hint)."""
        with pytest.raises(SurrealDbConnectionError) as info:
            require_supported_url(url)
        exc = info.value
        text = str(exc)
        assert "cannot open" in text
        assert "233" not in text
        assert exc.__cause__ is not None
        assert str(exc.__cause__) in text
        assert getattr(exc, "retryable", None) is False
        assert text.endswith(f"The URL schemes it accepts are: {', '.join(sorted(_SDK_SCHEMES))}.")

    def test_rocksdb_hint_ignores_the_scheme_case(self) -> None:
        with pytest.raises(SurrealDbConnectionError, match="issues/233"):
            require_supported_url("RocksDB:///x")

    def test_message_builders(self) -> None:
        """E1–E4: the exact texts of spec §5.5, built in one place."""
        assert embedded_module.live_unsupported("mem://") == (
            "Live queries need a WebSocket server connection (ws:// or wss://): the embedded engine ('mem://') "
            "has no notification channel to deliver them. Read the table's change feed with "
            "Model.objects().changes() instead, or connect to a server."
        )
        assert embedded_module.ephemeral_unsupported("mem://") == (
            "ephemeral_client() opens a second session on the configured database, which the embedded engine "
            "('mem://') cannot do: every in-process client is a database of its own. Use the shared client "
            "(get_client()), or connect to a server."
        )
        assert embedded_module.model_auth_unsupported("User", "signin", "mem://") == (
            "User.signin() runs on a session of its own so that the shared connection keeps its identity, and "
            "the embedded engine ('mem://') has a single session per database. Pass bind=True to sign that "
            "session in (every model then runs as this user, in every event loop of the process), or connect "
            "to a server."
        )
        assert embedded_module.changes_since_datetime_unsupported() == (
            "changes(since=<datetime>) is not available on the embedded engine of the surrealdb SDK 2.x: it keeps "
            "no timestamps for change-feed positions, so a datetime cannot be resolved. Pass a cursor "
            "(ChangeModelStream.cursor) or since=None."
        )

    async def test_is_embedded_follows_the_configured_url(self) -> None:
        await SurrealDBConnectionManager.unset_connection()
        try:
            assert SurrealDBConnectionManager.is_embedded() is False
            SurrealDBConnectionManager.set_connection("ws://h/rpc", "root", "root", "ns", "db")
            assert SurrealDBConnectionManager.is_embedded() is False
            SurrealDBConnectionManager.set_connection("mem://", "root", "root", "ns", "db")
            assert SurrealDBConnectionManager.is_embedded() is True
            SurrealDBConnectionManager.set_connection("rocksdb:///x", "root", "root", "ns", "db")
            assert SurrealDBConnectionManager.is_embedded() is False
        finally:
            await SurrealDBConnectionManager.unset_connection()

    def test_embedded_module_imports_no_other_orm_module(self) -> None:
        """Spec §6.2: a leaf module — ``_sdk``, ``exceptions`` and the standard library only."""
        tree = ast.parse(inspect.getsource(embedded_module))
        relative: set[str | None] = set()
        absolute: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    relative.add(node.module)
                else:
                    absolute.add((node.module or "").split(".")[0])
            elif isinstance(node, ast.Import):
                absolute.update(alias.name.split(".")[0] for alias in node.names)
        assert relative <= {"_sdk", "exceptions"}, relative
        assert absolute <= set(sys.stdlib_module_names), absolute - set(sys.stdlib_module_names)
        # #233, D10: ``rocksdb`` lives in E11's hint only, never in the classification.
        assert "rocksdb" not in inspect.getsource(embedded_module.url_kind)


class TestSetConnectionCredentials:
    """AC-3 (D1, D2): credentials are optional on an embedded URL; every existing call behaves as before."""

    async def test_positional_call_unchanged(self) -> None:
        try:
            SurrealDBConnectionManager.set_connection("ws://h/rpc", "root", "root", "ns", "db")
            assert SurrealDBConnectionManager.get_connection_kwargs() == {
                "url": "ws://h/rpc",
                "user": "root",
                "namespace": "ns",
                "database": "db",
            }
            assert SurrealDBConnectionManager.is_connection_set() is True
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_keyword_call_unchanged(self) -> None:
        try:
            SurrealDBConnectionManager.set_connection(
                url="ws://h/rpc", user="root", password="root", namespace="ns", database="db"
            )
            assert SurrealDBConnectionManager.get_connection_kwargs() == {
                "url": "ws://h/rpc",
                "user": "root",
                "namespace": "ns",
                "database": "db",
            }
            assert SurrealDBConnectionManager.is_connection_set() is True
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_embedded_url_without_credentials_is_set(self) -> None:
        try:
            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
            assert SurrealDBConnectionManager.is_connection_set() is True
            assert SurrealDBConnectionManager.get_user() is None
            assert not SurrealDBConnectionManager.is_password_set()
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_embedded_url_keeps_credentials(self) -> None:
        """D2: kept (one configuration switches server <-> mem:// by URL alone), never sent to the engine."""
        try:
            SurrealDBConnectionManager.set_connection(url="mem://", user="root", password="root", namespace="t", database="t")
            assert SurrealDBConnectionManager.is_connection_set() is True
            assert SurrealDBConnectionManager.get_user() == "root"
            assert SurrealDBConnectionManager.is_password_set()
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_server_url_without_credentials_is_not_set(self) -> None:
        try:
            SurrealDBConnectionManager.set_connection(url="ws://h/rpc", namespace="t", database="t")
            assert SurrealDBConnectionManager.is_connection_set() is False
            with pytest.raises(ValueError) as info:
                await SurrealDBConnectionManager.get_client()
            assert str(info.value) == "Connection not been set."
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_embedded_url_without_selection_is_not_set(self) -> None:
        try:
            SurrealDBConnectionManager.set_connection(url="mem://")
            assert SurrealDBConnectionManager.is_connection_set() is False
        finally:
            await SurrealDBConnectionManager.unset_connection()

    def test_signature(self) -> None:
        """D1: positional order unchanged; the four settings after the URL default to ``None``. v0.51.0 appends the
        keyword-only ``reconnect`` and ``renew_access``, both ``True`` by default."""
        parameters = inspect.signature(SurrealDBConnectionManager.set_connection).parameters
        assert list(parameters) == ["url", "user", "password", "namespace", "database", "reconnect", "renew_access"]
        assert parameters["url"].default is inspect.Parameter.empty
        for name in ("url", "user", "password", "namespace", "database"):
            assert parameters[name].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD, name
        for name in ("user", "password", "namespace", "database"):
            assert parameters[name].default is None, name
        for name in ("reconnect", "renew_access"):
            assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY, name
            assert parameters[name].default is True, name


def _set_refused(url: str, *, credentials: bool) -> None:
    if credentials:
        SurrealDBConnectionManager.set_connection(url=url, user="root", password="root", namespace="t", database="t")
    else:
        SurrealDBConnectionManager.set_connection(url=url, namespace="t", database="t")


def _assert_e11(exc: BaseException, *, rocksdb: bool) -> None:
    assert isinstance(exc, SurrealDbConnectionError)
    assert not isinstance(exc, ValueError)
    text = str(exc)
    assert "cannot open" in text
    assert ("issues/233" in text) is rocksdb
    if not rocksdb:
        assert "233" not in text
    assert exc.__cause__ is not None
    assert str(exc.__cause__) in text
    assert getattr(exc, "retryable", None) is False


class TestRefusedUrl:
    """AC-19 (D15), no server: a URL the SDK's parser refuses gets E11, before anything is constructed."""

    @pytest.mark.parametrize("credentials", [False, True], ids=["no-credentials", "credentials"])
    async def test_get_client_raises_e11(self, monkeypatch: pytest.MonkeyPatch, credentials: bool) -> None:
        calls = _count_constructions(monkeypatch)
        try:
            _set_refused("rocksdb:///x", credentials=credentials)
            with pytest.raises(SurrealDbConnectionError) as info:
                await SurrealDBConnectionManager.get_client()
            _assert_e11(info.value, rocksdb=True)
            assert calls == []
        finally:
            await SurrealDBConnectionManager.unset_connection()

    @pytest.mark.parametrize("credentials", [False, True], ids=["no-credentials", "credentials"])
    async def test_ephemeral_client_raises_e11(self, monkeypatch: pytest.MonkeyPatch, credentials: bool) -> None:
        calls = _count_constructions(monkeypatch)
        try:
            _set_refused("rocksdb:///x", credentials=credentials)
            with pytest.raises(SurrealDbConnectionError) as info:
                async with SurrealDBConnectionManager.ephemeral_client():
                    pytest.fail("ephemeral_client() opened a client on a refused URL")  # pragma: no cover
            _assert_e11(info.value, rocksdb=True)
            assert calls == []
        finally:
            await SurrealDBConnectionManager.unset_connection()

    @pytest.mark.parametrize("credentials", [False, True], ids=["no-credentials", "credentials"])
    async def test_validate_connection_is_false(self, monkeypatch: pytest.MonkeyPatch, credentials: bool) -> None:
        calls = _count_constructions(monkeypatch)
        try:
            _set_refused("rocksdb:///x", credentials=credentials)
            assert await SurrealDBConnectionManager.validate_connection() is False
            assert SurrealDBConnectionManager.is_embedded() is False
            assert calls == []
        finally:
            await SurrealDBConnectionManager.unset_connection()

    @pytest.mark.parametrize("credentials", [False, True], ids=["no-credentials", "credentials"])
    async def test_a_typo_gets_e11_without_the_rocksdb_hint(self, monkeypatch: pytest.MonkeyPatch, credentials: bool) -> None:
        calls = _count_constructions(monkeypatch)
        try:
            _set_refused("htp://h", credentials=credentials)
            with pytest.raises(SurrealDbConnectionError) as info:
                await SurrealDBConnectionManager.get_client()
            _assert_e11(info.value, rocksdb=False)
            assert calls == []
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_require_connection_raises_e11_first(self) -> None:
        """E11 whatever else is missing: ``require_connection()`` covers ephemeral clients and model auth."""
        try:
            SurrealDBConnectionManager.set_connection(url="rocksdb:///x")
            assert SurrealDBConnectionManager.is_connection_set() is False
            with pytest.raises(SurrealDbConnectionError) as info:
                SurrealDBConnectionManager.require_connection()
            _assert_e11(info.value, rocksdb=True)
        finally:
            await SurrealDBConnectionManager.unset_connection()


class TestRefusedUrlCachedClientE2E:
    """AC-19 on a server (both lines): E11 is checked before the per-loop fast path, so a cached client is
    not handed back once the URL changed to one the SDK refuses."""

    async def test_e11_wins_over_the_cached_server_client(self) -> None:
        try:
            SurrealDBConnectionManager.set_connection(
                url=_ws_url(), user="root", password="root", namespace="ns", database="db"
            )
            server = await SurrealDBConnectionManager.get_client()
            assert server is not None
            await SurrealDBConnectionManager.set_url("rocksdb:///x")
            with pytest.raises(SurrealDbConnectionError) as info:
                await SurrealDBConnectionManager.get_client()
            _assert_e11(info.value, rocksdb=True)
        finally:
            await SurrealDBConnectionManager.unset_connection()


class TestEmbeddedOpenE2E:
    """AC-4 (D2), no server: the engine is opened with ``connect()`` and never signed in as the configured user."""

    async def test_open_never_signs_in(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _record_calls(monkeypatch, "signin", "connect", "use")
        urls = _count_constructions(monkeypatch)
        SurrealDBConnectionManager.set_connection(url="mem://", user="root", password="root", namespace="t", database="t")
        try:
            client = await SurrealDBConnectionManager.get_client()
            assert type(client).__name__ == "AsyncEmbeddedSurrealConnection"
            assert urls == ["mem://"]
            assert _calls_of(calls, client, "signin") == []
            assert [(name, args, kwargs) for name, owner, args, kwargs in calls if name == "connect"] == [("connect", (), {})]
            assert _calls_of(calls, client, "connect", "use") == [("connect", ()), ("use", ("t", "t"))]
            await Person(id="ada", name="Ada", age=36).save()
            got = await Person.objects().get("ada")
            assert (got.name, got.age) == ("Ada", 36)
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_a_stored_session_is_replayed_after_a_close_on_surrealkv(self, tmp_path: Path) -> None:
        async with embedded(f"surrealkv://{tmp_path / 'kv'}") as client:
            await client.query(_ACCOUNT_DDL)
            tokens = await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            del client  # the closed-client rule: the path is reopened below
            await SurrealDBConnectionManager.close_connection()
            assert not SurrealDBConnectionManager.is_connected()
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "a@x"
            assert SurrealDBConnectionManager.get_session_token() == tokens.access

    async def test_a_stored_session_is_refused_then_forgotten_on_a_new_mem_database(self) -> None:
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            assert SurrealDBConnectionManager.get_session_token() is not None
            await SurrealDBConnectionManager.close_connection()
            with pytest.raises(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.get_client()
            assert SurrealDBConnectionManager.get_session_token() is None
            again = await SurrealDBConnectionManager.get_client()
            assert again is not client
            assert await SurrealDBConnectionManager.info() is None  # the in-process owner
            assert await Person.objects().count() == 0

    async def test_a_bad_path_raises_e5(self) -> None:
        url = "surrealkv:///proc/forbidden/kv"
        SurrealDBConnectionManager.set_connection(url=url, namespace="t", database="t")
        try:
            with pytest.raises(SurrealDbConnectionError, match="Can't open the embedded database") as info:
                await SurrealDBConnectionManager.get_client()
            exc = info.value
            assert getattr(exc, "retryable", None) is False
            assert exc.__cause__ is not None
            assert str(exc) == f"Can't open the embedded database {url!r}: {exc.__cause__}"
            assert not SurrealDBConnectionManager.is_connected()
            assert _slot_client() is None
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_a_failed_selection_at_open_closes_the_half_opened_engine(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _record_calls(monkeypatch, "close")
        _failing(monkeypatch, "use")
        SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
        try:
            with pytest.raises(SurrealDbConnectionError, match="Can't open the embedded database 'mem://': boom"):
                await SurrealDBConnectionManager.get_client()
            assert [name for name, *_ in calls] == ["close"]
            assert _slot_client() is None
        finally:
            await SurrealDBConnectionManager.unset_connection()


class TestOneEnginePerProcessE2E:
    """AC-5 a–f, h–k (D3), no server: one embedded client for every event loop and thread of the process."""

    async def test_every_loop_sees_one_database(self) -> None:
        async with embedded() as client:
            await Person(id="main", name="Main").save()

            async def from_another_loop() -> tuple[int, int]:
                other = await SurrealDBConnectionManager.get_client()
                seen = await Person.objects().count()
                await Person(id="thread", name="Thread").save()
                return id(other), seen

            other_id, seen = await _in_new_loop(from_another_loop)
            assert other_id == id(client)
            assert seen == 1
            assert await Person.objects().count() == 2
            assert await SurrealDBConnectionManager.get_client() is client

    async def test_concurrent_first_calls_open_one_engine(self, monkeypatch: pytest.MonkeyPatch) -> None:
        urls = _count_constructions(monkeypatch)
        SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
        try:

            async def twenty() -> set[int]:
                clients = await asyncio.gather(*(SurrealDBConnectionManager.get_client() for _ in range(20)))
                return {id(client) for client in clients}

            first, second, *here = await asyncio.gather(
                _in_new_loop(twenty), _in_new_loop(twenty), *(SurrealDBConnectionManager.get_client() for _ in range(20))
            )
            assert urls == ["mem://"]
            assert first | second | {id(client) for client in here} == {id(_slot_client())}
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_a_close_from_another_loop_closes_it_for_every_loop(self) -> None:
        async with embedded() as client:
            await Person(id="ada", name="Ada").save()
            del client
            await _in_new_loop(SurrealDBConnectionManager.close_connection)
            assert not SurrealDBConnectionManager.is_connected()
            assert await Person.objects().count() == 0  # a new, empty mem:// database

    async def test_another_url_closes_the_old_engine(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        calls = _record_calls(monkeypatch, "close")
        async with embedded() as client:
            SurrealDBConnectionManager.set_connection(url=f"surrealkv://{tmp_path / 'kv'}", namespace="t", database="t")
            new = await SurrealDBConnectionManager.get_client()
            assert new is not client
            assert _calls_of(calls, client) == [("close", ())]
            assert _calls_of(calls, new) == []
            del new

    async def test_another_database_resets_the_session_on_the_same_engine(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async with embedded(database="a") as client:
            await Person(id="ada", name="Ada").save()
            calls = _record_calls(monkeypatch, "invalidate", "use", "close")
            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="b")
            assert await SurrealDBConnectionManager.get_client() is client
            # The session is still the in-process owner: only the new selection (v0.50.0, D17).
            assert _calls_of(calls, client) == [("use", ("t", "b"))]
            assert await Person.objects().count() == 0
            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="a")
            assert await Person.objects().count() == 1
            assert await SurrealDBConnectionManager.get_client() is client

    async def test_validate_connection_keeps_the_database(self, monkeypatch: pytest.MonkeyPatch) -> None:
        urls = _count_constructions(monkeypatch)
        async with embedded() as client:
            await Person(id="ada", name="Ada").save()
            assert await SurrealDBConnectionManager.validate_connection() is True
            assert await SurrealDBConnectionManager.set_database("t", reconnect=True) is True
            assert await SurrealDBConnectionManager.get_client() is client
            assert await Person.objects().count() == 1
            assert urls == ["mem://"]

    async def test_validate_connection_opens_the_engine(self) -> None:
        SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
        try:
            assert await SurrealDBConnectionManager.validate_connection() is True
            assert SurrealDBConnectionManager.is_connected()
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_validate_connection_is_false_when_the_engine_cannot_open(self) -> None:
        SurrealDBConnectionManager.set_connection(url="surrealkv:///proc/forbidden/kv", namespace="t", database="t")
        try:
            assert await SurrealDBConnectionManager.validate_connection() is False
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_is_connected_follows_the_slot(self) -> None:
        SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
        try:
            assert SurrealDBConnectionManager.is_connected() is False
            assert await asyncio.to_thread(SurrealDBConnectionManager.is_connected) is False
            await SurrealDBConnectionManager.get_client()
            assert SurrealDBConnectionManager.is_connected() is True
            assert await asyncio.to_thread(SurrealDBConnectionManager.is_connected) is True  # outside any loop
            await SurrealDBConnectionManager.close_connection()
            assert SurrealDBConnectionManager.is_connected() is False
        finally:
            await SurrealDBConnectionManager.unset_connection()

    @pytest.mark.parametrize("closer", ["close_all_connections", "unset_connection"])
    async def test_close_all_and_unset_close_the_slot(self, monkeypatch: pytest.MonkeyPatch, closer: str) -> None:
        calls = _record_calls(monkeypatch, "close")
        SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
        try:
            client = await SurrealDBConnectionManager.get_client()
            await getattr(SurrealDBConnectionManager, closer)()
            assert SurrealDBConnectionManager.is_connected() is False
            assert _slot_client() is None
            assert _calls_of(calls, client) == [("close", ())]
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_an_embedded_close_clears_the_function_signature_cache(self) -> None:
        async with embedded():
            _signatures()[("mem://", "t", "t", "fn::x")] = ("a",)
            await SurrealDBConnectionManager.close_connection()
            assert SurrealDBConnectionManager.function_signature_cache_size() == 0

    async def test_a_server_close_with_no_engine_keeps_the_function_signature_cache(self) -> None:
        """v0.24.1 behaviour: with the slot empty, close_connection() changes nothing it did not change before."""
        SurrealDBConnectionManager.set_connection("ws://127.0.0.1:1/rpc", "root", "root", "ns", "db")
        try:
            _signatures()[("mem://", "t", "t", "fn::x")] = ("a",)
            await SurrealDBConnectionManager.close_connection()
            assert SurrealDBConnectionManager.function_signature_cache_size() == 1
        finally:
            SurrealDBConnectionManager.clear_function_signature_cache()
            await SurrealDBConnectionManager.unset_connection()

    async def test_a_url_changed_while_waiting_for_the_guard_is_served_as_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A server URL configured by another thread meanwhile is never opened into the embedded slot."""
        real_guard = SurrealDBConnectionManager._embedded_guard

        @contextlib.asynccontextmanager
        async def switching_guard() -> AsyncIterator[None]:
            SurrealDBConnectionManager.set_connection("ws://127.0.0.1:1/rpc", "root", "root", "ns", "db")
            async with real_guard():
                yield

        SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
        urls = _count_constructions(monkeypatch)
        monkeypatch.setattr(SurrealDBConnectionManager, "_embedded_guard", switching_guard)
        try:
            with pytest.raises(SurrealDbConnectionError, match="Can't connect to the database"):
                await SurrealDBConnectionManager.get_client()
            assert urls == ["ws://127.0.0.1:1/rpc"]
            assert _slot_client() is None
        finally:
            await SurrealDBConnectionManager.unset_connection()


class TestSelectionResetE2E:
    """AC-20 (D16, D18), no server: a namespace/database change returns the shared session to the in-process
    owner and ends the stored session; a failed reset raises E12 and keeps the engine."""

    async def test_a_database_change_after_a_signup_returns_to_the_owner(self) -> None:
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "a@x"

            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="other")
            assert await SurrealDBConnectionManager.get_client() is client
            assert await SurrealDBConnectionManager.info() is None
            await Person(id="bob", name="Bob").save()
            assert (await Person.objects().get("bob")).name == "Bob"

            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
            assert await SurrealDBConnectionManager.get_client() is client
            assert await SurrealDBConnectionManager.info() is None
            rows = await _client.query(client, "SELECT email FROM user;")
            assert [row["email"] for row in rows] == ["a@x"]

    @pytest.mark.parametrize("setter", ["set_database", "set_namespace"])
    async def test_set_database_or_namespace_ends_the_stored_session(self, setter: str) -> None:
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            await SurrealDBConnectionManager.signin(access="account", variables=_ACCOUNT)
            assert SurrealDBConnectionManager.get_session_token() is not None
            assert await getattr(SurrealDBConnectionManager, setter)("other") is True
            assert SurrealDBConnectionManager.get_session_token() is None
            assert await SurrealDBConnectionManager.info() is None
            await Person(id="bob", name="Bob").save()
            assert await Person.objects().count() == 1
            assert await SurrealDBConnectionManager.get_client() is client

    @pytest.mark.parametrize("setter", ["set_database", "set_namespace"])
    async def test_the_same_value_keeps_the_stored_session(self, setter: str) -> None:
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            tokens = await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            assert await getattr(SurrealDBConnectionManager, setter)("t") is True
            assert SurrealDBConnectionManager.get_session_token() == tokens.access
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "a@x"

    async def test_a_server_url_keeps_the_stored_session_on_a_database_change(self) -> None:
        """§14.5: unchanged for server URLs in v0.25.0."""
        SurrealDBConnectionManager.set_connection("ws://127.0.0.1:1/rpc", "root", "root", "ns", "db")
        try:
            default_connection_class()._SurrealDBConnectionManager__session_token = "s"  # type: ignore[attr-defined]
            assert await SurrealDBConnectionManager.set_database("other") is True
            assert await SurrealDBConnectionManager.set_namespace("other") is True
            assert SurrealDBConnectionManager.get_session_token() == "s"
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_a_failed_reset_raises_e12_and_keeps_the_engine(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _record_calls(monkeypatch, "close")
        async with embedded() as client:
            await Person(id="ada", name="Ada").save()
            failing = _failing(monkeypatch, "use")
            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="other")
            with pytest.raises(SurrealDbConnectionError, match="Can't select namespace") as info:
                await SurrealDBConnectionManager.get_client()
            exc = info.value
            assert str(exc) == "Can't select namespace 't' and database 'other' on the embedded database 'mem://': boom"
            assert getattr(exc, "retryable", None) is False
            assert isinstance(exc.__cause__, RuntimeError)
            assert str(exc.__cause__) == "boom"
            assert await SurrealDBConnectionManager.validate_connection() is False
            assert SurrealDBConnectionManager.is_connected() is True
            assert _calls_of(calls, client) == []

            failing[0] = False
            assert await SurrealDBConnectionManager.get_client() is client
            assert await Person.objects().count() == 0  # the database "other"
            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
            assert await Person.objects().count() == 1
            assert await SurrealDBConnectionManager.get_client() is client

    async def test_a_stale_selection_replays_the_stored_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """What a model-auth failure relies on (spec §6.6): the reset puts the stored identity back."""
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            calls = _record_calls(monkeypatch, "invalidate", "use", "authenticate")
            _mark_selection_stale()
            assert await SurrealDBConnectionManager.get_client() is client
            assert [name for name, _ in _calls_of(calls, client)] == ["invalidate", "use", "authenticate"]
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "a@x"

    async def test_a_stale_selection_with_a_refused_token_forgets_it(self) -> None:
        async with embedded() as client:
            default_connection_class()._SurrealDBConnectionManager__session_token = "not-a-token"  # type: ignore[attr-defined]
            _mark_selection_stale()
            with pytest.raises(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.get_client()
            assert SurrealDBConnectionManager.get_session_token() is None
            assert await SurrealDBConnectionManager.get_client() is client

    async def test_a_refused_replay_is_never_renewed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """v0.51.0 renews a refused stored session on a server URL's new client only: the embedded engine keeps its
        v0.25.0 path (spec §5.6), even with a refresh token stored and a server that would renew it."""
        async with embedded() as client:
            renewals: list[Any] = []

            async def renew_on_client(cls: Any, *args: Any) -> Any:
                renewals.append(args)  # pragma: no cover - the assertion below fails first
                raise AssertionError("the embedded engine never renews")

            monkeypatch.setattr(SurrealDBConnectionManager, "_renew_on_client", classmethod(renew_on_client))
            default = default_connection_class()
            default._SurrealDBConnectionManager__session_token = "not-a-token"  # type: ignore[attr-defined]
            default._SurrealDBConnectionManager__refresh_token = "a-refresh-token"  # type: ignore[attr-defined]
            _mark_selection_stale()
            with pytest.raises(SurrealDbAuthenticationError, match="restoring the session"):
                await SurrealDBConnectionManager.get_client()
            assert renewals == []
            assert SurrealDBConnectionManager.get_session_token() is None
            assert SurrealDBConnectionManager.get_refresh_token() is None
            assert await SurrealDBConnectionManager.get_client() is client
            assert await SurrealDBConnectionManager.info() is None

    async def test_a_connection_failure_during_the_replay_keeps_the_selection_stale(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with embedded() as client:
            dropped = [True]
            real_replay = SurrealDBConnectionManager._replay_session

            async def replay(cls: Any, target: Any, **options: Any) -> None:
                if dropped[0]:
                    raise SurrealDbConnectionError("The connection dropped while restoring the session.")
                await real_replay(target, **options)

            monkeypatch.setattr(SurrealDBConnectionManager, "_replay_session", classmethod(replay))
            calls = _record_calls(monkeypatch, "invalidate", "use")
            _mark_selection_stale()
            with pytest.raises(SurrealDbConnectionError, match="restoring the session"):
                await SurrealDBConnectionManager.get_client()
            dropped[0] = False
            assert await SurrealDBConnectionManager.get_client() is client
            # Selected again: still stale. The session never stopped being the owner, so no invalidate() (v0.50.0, D17).
            assert _calls_of(calls, client) == [("use", ("t", "t")), ("use", ("t", "t"))]


class TestServerClientsUntouchedE2E:
    """AC-5 (g), slot server (both lines): an embedded interlude neither closes nor replaces the loop's server
    client, and the engine waits in its slot while the server URL is configured."""

    async def test_the_server_client_survives_an_embedded_interlude(self) -> None:
        settings: dict[str, Any] = {
            "url": _ws_url(),
            "user": "root",
            "password": "root",
            "namespace": "ns",
            "database": "db",
        }
        try:
            SurrealDBConnectionManager.set_connection(**settings)
            server = await SurrealDBConnectionManager.get_client()

            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
            engine = await SurrealDBConnectionManager.get_client()
            assert engine is not server
            await Person(id="ada", name="Ada").save()
            assert await Person.objects().count() == 1

            SurrealDBConnectionManager.set_connection(**settings)
            assert await SurrealDBConnectionManager.get_client() is server
            assert await _client.query(server, "RETURN 1;") == 1
            assert _slot_client() is engine

            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
            assert await SurrealDBConnectionManager.get_client() is engine
            assert await Person.objects().count() == 1
        finally:
            await SurrealDBConnectionManager.unset_connection()

    @pytest.mark.parametrize("closer", ["close_connection", "reconnect", "async_with"])
    async def test_closing_the_engine_keeps_the_server_client_and_its_unstored_identity(self, closer: str) -> None:
        """On an embedded URL, ``close_connection()``, ``reconnect()`` and the exit of ``async with
        SurrealDBConnectionManager():`` close the engine only. The loop's server client, signed in with
        ``store=False`` (an identity no reconnect restores), is back after the block as it was: never silently
        replaced by a new connection as the configured user."""
        try:
            async with orm_client(_SERVER_ACCOUNT_TABLE) as server:
                await server.query(_SERVER_ACCOUNT_DDL, {})
                try:
                    await SurrealDBConnectionManager.signup(
                        access=_SERVER_ACCOUNT_ACCESS, variables={"email": "s@x", "pass": "p"}, store=False
                    )
                    assert SurrealDBConnectionManager.get_session_token() is None

                    async with embedded_database():
                        await Person(id="ada", name="Ada").save()
                        if closer == "close_connection":
                            await SurrealDBConnectionManager.close_connection()
                        elif closer == "reconnect":
                            await SurrealDBConnectionManager.reconnect()
                        else:
                            async with SurrealDBConnectionManager():
                                pass
                        assert SurrealDBConnectionManager.is_connected()  # the loop keeps its server client
                        assert await Person.objects().count() == 0  # the engine was closed: a new, empty one

                    assert await SurrealDBConnectionManager.get_client() is server
                    me = await SurrealDBConnectionManager.info()
                    assert me is not None and me["email"] == "s@x"
                finally:
                    await SurrealDBConnectionManager.invalidate()  # back to root for the cleanup
                    root = await SurrealDBConnectionManager.get_client()
                    await root.query(f"REMOVE ACCESS {_SERVER_ACCOUNT_ACCESS} ON DATABASE;", {})
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_a_server_stream_survives_an_embedded_close(self) -> None:
        """Its live readers are not released either: the stream still receives once the server is back."""
        settings: dict[str, Any] = {
            "url": _ws_url(),
            "user": "root",
            "password": "root",
            "namespace": "ns",
            "database": "db",
        }
        try:
            async with orm_client("emb_watched") as server:
                await server.query("DEFINE TABLE emb_watched SCHEMALESS;", {})
                stream = await EmbWatched.objects().watch().start()
                try:
                    SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
                    await SurrealDBConnectionManager.close_connection()

                    SurrealDBConnectionManager.set_connection(**settings)
                    assert await SurrealDBConnectionManager.get_client() is server
                    await EmbWatched(id="w1", name="W").save()
                    [event] = await _take(stream, 1)
                    assert event["action"] == LiveAction.CREATE
                finally:
                    await stream.stop()
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_an_embedded_close_keeps_a_lost_identity(self) -> None:
        """Nor is a server loop's lost-identity guard lifted: ``close_connection()`` on the engine says nothing
        about which identity the next server connection should have. (No server: the guard raises first.)"""
        lost: Any = default_connection_class()._SurrealDBConnectionManager__lost_identity  # type: ignore[attr-defined]
        try:
            SurrealDBConnectionManager.set_connection(
                url=_ws_url(), user="root", password="root", namespace="ns", database="db"
            )
            lost.add(asyncio.get_running_loop())
            await SurrealDBConnectionManager.set_url("mem://")
            await SurrealDBConnectionManager.close_connection()
            await SurrealDBConnectionManager.set_url(_ws_url())
            with pytest.raises(SurrealDbAuthenticationError, match="dropped while it was authenticated"):
                await SurrealDBConnectionManager.get_client()
        finally:
            lost.clear()
            await SurrealDBConnectionManager.unset_connection()

    @pytest.mark.parametrize(
        "call",
        [
            "invalidate",
            "signin",
            "signup",
            "authenticate",
            "model_signin_bind",
            "model_signup_bind",
            "model_authenticate_bind",
        ],
    )
    async def test_an_identity_set_on_the_engine_keeps_a_lost_identity(self, call: str) -> None:
        """Nor is it lifted by an identity set on the engine — connection-level ``signin()``/``signup()``/
        ``authenticate()``/``invalidate()`` or model auth with ``bind=True``, as ``close_connection()``: the
        engine's session says nothing about the server identity of the loop. (No server: the guard raises
        first.)"""
        lost: Any = default_connection_class()._SurrealDBConnectionManager__lost_identity  # type: ignore[attr-defined]
        try:
            SurrealDBConnectionManager.set_connection(
                url=_ws_url(), user="root", password="root", namespace="ns", database="db"
            )
            await SurrealDBConnectionManager.set_url("mem://")
            engine = await SurrealDBConnectionManager.get_client()
            await engine.query(_ACCOUNT_DDL)
            await EmbUser.define_access()
            account = await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            user = await EmbUser.signup(email="u@x", password="p", bind=True)
            await SurrealDBConnectionManager.invalidate()

            lost.add(asyncio.get_running_loop())
            if call == "invalidate":
                await SurrealDBConnectionManager.invalidate()
            elif call == "signin":
                await SurrealDBConnectionManager.signin(access="account", variables=_ACCOUNT)
            elif call == "signup":
                await SurrealDBConnectionManager.signup(access="account", variables={"email": "b@x", "pass": "p"})
            elif call == "authenticate":
                await SurrealDBConnectionManager.authenticate(account.access)
            elif call == "model_signin_bind":
                await EmbUser.signin(email="u@x", password="p", bind=True)
            elif call == "model_signup_bind":
                await EmbUser.signup(email="v@x", password="p", bind=True)
            else:
                await EmbUser.authenticate(user.tokens.access, bind=True)

            await SurrealDBConnectionManager.set_url(_ws_url())
            with pytest.raises(SurrealDbAuthenticationError, match="dropped while it was authenticated"):
                await SurrealDBConnectionManager.get_client()
        finally:
            lost.clear()
            await SurrealDBConnectionManager.unset_connection()


# --- Task 4: the ORM on the engine (spec §1.5, §7; AC-6, AC-7, AC-11; D5, D7) -----------------------------
#
# Every class below writes sequentially, or on tables it defined first (the concurrency rule of spec M27: a
# fresh engine raises the retryable conflict on concurrent first writes to an undefined table).


class EmbBorn(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="emb_born")

    id: str | None = None
    name: str = ""
    created: datetime | None = None


class EmbFollows(BaseSurrealEdge):
    model_config = SurrealConfigDict(table_name="emb_follows")

    weight: int = 1


class EmbScored(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="emb_scored")

    id: str | None = None
    a: int = 0
    b: int = 0
    total: Computed[int] = computed("a + b")


class EmbRich(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="emb_rich")

    id: str | None = None
    ttl: timedelta | None = None
    day: date | None = None
    price: Decimal | None = None
    seats: set[int] = set()
    hours: Range[int] | None = None


class EmbPlace(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="emb_place")

    id: str | None = None
    location: PointField = None


class Counter(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="counter")

    id: str | None = None
    n: int = 0


class Mark(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="mark")

    id: str | None = None
    tag: str = ""


class EmbTxRow(BaseSurrealModel):
    """``age`` accepts what the table refuses (issue #268): ``-1`` fails its ASSERT, ``"abc"`` its type."""

    model_config = SurrealConfigDict(table_name="emb_tx_row")

    id: str | None = None
    age: int | str


#: Reference points as (longitude, latitude), the values of ``tests/test_geo_types.py``: NEAR is 697.5 m from
#: B, A 1395.0 m, PARIS thousands of kilometres.
_B = (-73.99, 40.75)
_NEAR = (-73.985, 40.745)
_A = (-73.98, 40.74)
_PARIS = (2.35, 48.85)


def test_the_boundary_guard_still_covers_every_pre_existing_module() -> None:
    """The encoding-boundary guard of ``conftest.py`` is lifted for this new module only (v0.25.0), beside the
    modules of v0.23.0, v0.24.0 and v0.24.3 (#235), and for ``tests/test_time_travel.py`` (v0.26.0),
    ``tests/test_subqueries.py`` (v0.27.0), ``tests/test_query_cache.py`` (v0.28.0),
    ``tests/test_introspection.py`` (v0.30.0), ``tests/test_table_ddl.py`` (v0.34.0), ``tests/test_vector.py``
    (v0.36.0), ``tests/test_factories.py``, ``tests/test_pytest_plugin.py`` and ``tests/test_factories_docs.py``
    (v0.40.0), ``tests/test_sdk3_values.py`` and ``tests/test_query_order.py`` (v0.50.0), and
    ``tests/test_typed_lookups.py`` (#220, which sends the native values of string filters), new too."""
    assert (
        frozenset(
            {
                "tests.test_encoding",
                "tests.test_rich_types",
                "tests.test_rich_fields",
                "tests.test_geo_types",
                "tests.test_geo_fields",
                "tests.test_decoding",
                "tests.test_embedded",
                "tests.test_time_travel",
                "tests.test_subqueries",
                "tests.test_query_cache",
                "tests.test_introspection",
                "tests.test_table_ddl",
                "tests.test_vector",
                "tests.test_factories",
                "tests.test_pytest_plugin",
                "tests.test_factories_docs",
                "tests.test_sdk3_values",
                "tests.test_query_order",
                "tests.test_typed_lookups",
            }
        )
        == _REWRITE_MODULES
    )


class TestCoreOrmEmbeddedE2E:
    """AC-6, no server: the ORM's core API on ``mem://``, unchanged (spec §1.5)."""

    async def test_crud_queries_and_ordering(self) -> None:
        async with embedded():
            ada = await Person(id="ada", name="Ada", age=36).save()
            assert ada.id == "ada"
            anon = await Person(name="Anon", age=20).save()
            assert anon.get_id() is not None
            await Person(id="bob", name="Bob", age=25).save()

            assert (await Person.objects().get("ada")).name == "Ada"
            assert (await Person.objects().get(anon.get_id())).name == "Anon"
            assert {p.name for p in await Person.objects().filter(age__gte=25).exec()} == {"Ada", "Bob"}
            assert [p.name for p in await Person.objects().order_by("-age").exec()] == ["Ada", "Bob", "Anon"]
            assert [p.name for p in await Person.objects().order_by("age").limit(2).exec()] == ["Anon", "Bob"]
            first = await Person.objects().order_by("-age").first()
            assert first.name == "Ada"
            assert await Person.objects().count() == 3

            ada.age = 37
            await ada.update()
            assert (await Person.objects().get("ada")).age == 37
            await ada.merge(name="Ada L.")
            got = await Person.objects().get("ada")
            assert (got.name, got.age) == ("Ada L.", 37)
            await got.delete()
            assert await Person.objects().count() == 2

    async def test_bulk_operations_and_aggregations(self) -> None:
        async with embedded():
            created = await Person.objects().bulk_create(
                [Person(id="a", name="A", age=10), Person(id="b", name="B", age=20), Person(id="c", name="C", age=30)]
            )
            assert len(created) == 3
            assert await Person.objects().count() == 3
            assert await Person.objects().filter(age__gte=20).bulk_update(name="old") == 2
            assert sorted(p.id for p in await Person.objects().filter(name="old").exec()) == ["b", "c"]
            assert await Person.objects().avg("age") == pytest.approx(20)
            rows = await Person.objects().values("name").annotate(count=Count(), mean=Avg("age")).exec()
            assert {r["name"]: (r["count"], r["mean"]) for r in rows} == {"A": (1, 10), "old": (2, 25)}
            assert await Person.objects().filter(name="old").bulk_delete() == 2
            assert [p.id for p in await Person.objects().exec()] == ["a"]

    async def test_upsert_get_or_create_and_update_or_create(self) -> None:
        async with embedded():
            await Person(id="ada", name="Ada", age=36).upsert()
            await Person(id="ada", name="Ada R.").upsert()  # a full replace
            got = await Person.objects().get("ada")
            assert (got.name, got.age) == ("Ada R.", 0)

            made, created = await Person.objects().get_or_create(name="Bob", defaults={"age": 25})
            assert created is True
            again, created = await Person.objects().get_or_create(name="Bob", defaults={"age": 99})
            assert created is False
            assert again.age == 25
            assert made.get_id() is not None

            updated, created = await Person.objects().update_or_create(name="Bob", defaults={"age": 26})
            assert created is False
            assert updated.age == 26
            fresh, created = await Person.objects().update_or_create(name="Cy", defaults={"age": 5})
            assert created is True
            assert fresh.age == 5
            assert await Person.objects().count() == 3

    async def test_patch_and_atomic_increment(self) -> None:
        async with embedded():
            ada = await Person(id="ada", name="Ada", age=36).save()
            await ada.patch([{"op": "replace", "path": "/name", "value": "Ada P."}])
            assert ada.name == "Ada P."
            await ada.atomic_increment("age", 2)
            got = await Person.objects().get("ada")
            assert (got.name, got.age) == ("Ada P.", 38)

    async def test_server_values(self) -> None:
        async with embedded():
            before = datetime.now(UTC) - timedelta(minutes=1)
            born = await EmbBorn(id="b", name="B").save(server_values={"created": SurrealFunc("time::now()")})
            assert born.created is not None
            assert born.created > before
            stored = await EmbBorn.objects().get("b")
            assert stored.created == born.created

    async def test_relate_and_traverse(self) -> None:
        async with embedded():
            alice = await Person(id="alice", name="Alice").save()
            bob = await Person(id="bob", name="Bob").save()
            charlie = await Person(id="charlie", name="Charlie").save()
            assert await alice.relate("knows", bob)
            assert await bob.relate("knows", charlie)
            assert await alice.traverse("->knows->person") == [RecordID("person", "bob")]
            assert await alice.traverse("->knows->person->knows->person") == [RecordID("person", "charlie")]
            following = await alice.get_related("knows", direction="out", model_class=Person)
            assert [p.name for p in following] == ["Bob"]

    async def test_a_typed_edge_through_insert_relation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SDK 3.0 has no ``insert_relation()``: the ORM sends ``insert(table, data, relation=True)``."""
        calls = _record_calls(monkeypatch, "insert")
        async with embedded() as client:
            await Person(id="alice", name="Alice").save()
            await Person(id="bob", name="Bob").save()
            edge = await EmbFollows(in_=RecordID("person", "alice"), out=RecordID("person", "bob"), weight=3).save()
            assert isinstance(edge.id, RecordID)
            assert [name for name, _ in _calls_of(calls, client)] == ["insert"]
            assert [kwargs for name, owner, _, kwargs in calls if owner == id(client)] == [{"relation": True}]
            [stored] = await EmbFollows.objects().exec()
            assert (stored.in_, stored.out, stored.weight) == (RecordID("person", "alice"), RecordID("person", "bob"), 3)
            followers = await Person(id="bob", name="Bob").get_related(EmbFollows, direction="in", model_class=Person)
            assert [p.name for p in followers] == ["Alice"]

    async def test_call_function_with_named_params(self) -> None:
        async with embedded() as client:
            await client.query("DEFINE FUNCTION fn::add($a: int, $b: int) { RETURN $a + $b; };")
            assert await SurrealDBConnectionManager.call_function("fn::add", params={"b": 2, "a": 40}) == 42
            assert await Person.call_function("fn::add", [1, 2]) == 3

    async def test_define_computed_fields_and_read_back(self) -> None:
        async with embedded():
            assert await EmbScored.define_computed_fields() == EmbScored.computed_field_ddl()
            saved = await EmbScored(id="s", a=2, b=3).save()
            assert saved.total == 5
            assert (await EmbScored.objects().get("s")).total == 5


class TestRichAndGeoEmbeddedE2E:
    """AC-6, no server: rich and geometry values cross the encoding boundary on the engine too."""

    async def test_rich_values_round_trip(self) -> None:
        async with embedded():
            saved = await EmbRich(
                id="r",
                ttl=timedelta(hours=1, minutes=30),
                day=date(2026, 1, 2),
                price=Decimal("12.50"),
                seats={3, 1, 2},
                hours=Range(BoundIncluded(9), BoundExcluded(17)),
            ).save()
            got = await EmbRich.objects().get("r")
            assert got.model_dump() == saved.model_dump()
            assert type(got.ttl) is timedelta
            assert type(got.day) is date
            assert got.seats == {1, 2, 3}
            assert got.hours == Range(BoundIncluded(9), BoundExcluded(17))

    async def test_nearby_and_geo_distance(self) -> None:
        async with embedded():
            for key, point in (("near", _NEAR), ("a", _A), ("paris", _PARIS)):
                await EmbPlace(id=key, location=GeometryPoint(*point)).save()
            found = await EmbPlace.objects().nearby("location", GeometryPoint(*_B), 2000).exec()
            assert sorted(p.id for p in found) == ["a", "near"]
            rows = await EmbPlace.objects().annotate(dist=GeoDistance("location", GeometryPoint(*_B))).order_by("dist").exec()
            assert [r.id for r in rows] == ["near", "a", "paris"]
            assert rows[0].dist == pytest.approx(697.5104962226121, abs=1e-3)
            assert rows[1].dist == pytest.approx(1395.0401142718986, abs=1e-3)
            assert rows[2].dist > 5_000_000


class EmbReadAny(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="emb_read")

    id: str | None = None
    v: Any = None


class EmbReadDelta(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="emb_read")

    id: str | None = None
    v: timedelta | None = None


def _require_read_hook() -> None:
    """Skip unless the clients the ORM opens get the read hook of ``decoding.py`` (#235): the installed SDK
    cannot decode a degenerate geometry or an out-of-range datetime, and has the layout the hook knows."""
    if not decoding.active():
        pytest.skip("the installed surrealdb SDK reads these values itself: no read hook to install")


def _is_sdk_zero(value: Any) -> bool:
    """Whether *value* is the SDK's ``Duration(0)``: what the SDK reads for a zero duration."""
    return type(value) is surrealdb.Duration and value.elapsed == 0


def _assert_read_hook_on(client: Any) -> None:
    """*client*, an embedded client the ORM opened, decodes its responses through the read hook (#235): its
    ``_send`` is the SDK's own code, set on the instance, with ``decoding.decode`` as its module global."""
    assert isinstance(client, AsyncEmbeddedSurrealConnection)
    bound = vars(client).get("_send")
    assert isinstance(bound, types.MethodType), "the read hook is not installed on the embedded client"
    assert bound.__self__ is client
    assert bound.__func__.__code__ is AsyncEmbeddedSurrealConnection._send.__code__, "not the SDK's own code"
    assert bound.__func__.__globals__["decode"] is decoding.decode


class TestReadHookEmbeddedE2E:
    """#235 on the embedded engine, no server: the client ``get_client()`` opens on an embedded URL, and the one
    of an ``embedded_database()`` block, read degenerate geometries and out-of-range datetimes as in 0.40.x, as a
    server's do; zero durations are the SDK's own."""

    async def test_get_client_installs_the_hook(self) -> None:
        _require_read_hook()
        async with embedded() as client:
            _assert_read_hook_on(client)
            assert _is_sdk_zero(await _client.query(client, "RETURN 0ns;", {}))

    async def test_embedded_database_block_installs_the_hook(self) -> None:
        _require_read_hook()
        async with embedded_database() as client:
            _assert_read_hook_on(client)
            assert _is_sdk_zero(await _client.query(client, "RETURN 0s;", {}))

    @pytest.mark.parametrize("literal", ["0s", "0ns"])
    async def test_zero_duration_written_raw_reads_back(self, literal: str) -> None:
        _require_read_hook()
        async with embedded() as client:
            await _client.query(client, f"CREATE emb_read:one SET v = {literal} RETURN NONE;", {})
            assert _is_sdk_zero((await EmbReadAny.objects().get("one")).v)
            assert (await EmbReadDelta.objects().filter(v=timedelta(0)).exec())[0].v == timedelta(0)
            assert (await EmbReadDelta.raw_query("SELECT * FROM emb_read:one;"))[0].v == timedelta(0)

    async def test_zero_duration_written_by_the_orm_is_stored_as_a_duration(self) -> None:
        _require_read_hook()
        async with embedded() as client:
            await EmbReadDelta(id="zero", v=timedelta(0)).save()
            assert (await EmbReadDelta.objects().get("zero")).v == timedelta(0)
            assert (
                await _client.query(client, "RETURN type::is_duration((SELECT VALUE v FROM ONLY emb_read:zero));", {}) is True
            )

    @pytest.mark.parametrize(
        ("literal", "expected"),
        [
            ("{type: 'LineString', coordinates: [[1, 2]]}", {"type": "LineString", "coordinates": [[1, 2]]}),
            (
                "{type: 'MultiLineString', coordinates: [[[1, 2]], [[3, 4], [5, 6]]]}",
                {"type": "MultiLineString", "coordinates": [[[1, 2]], [[3, 4], [5, 6]]]},
            ),
            (
                "{type: 'Polygon', coordinates: [[[0, 0], [1, 0], [0, 0]]]}",
                {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [0, 0]]]},
            ),
        ],
        ids=["line-1-point", "multiline-with-a-1-point-line", "polygon-3-point-ring"],
    )
    async def test_degenerate_geometry_reads_as_geojson(self, literal: str, expected: dict[str, Any]) -> None:
        _require_read_hook()
        async with embedded() as client:
            await _client.query(client, f"CREATE emb_read:one SET v = {literal} RETURN NONE;", {})
            assert (await EmbReadAny.objects().get("one")).v == expected
            assert (await EmbReadAny.objects().exec())[0].v == expected

    @pytest.mark.parametrize(
        ("literal", "expected"),
        [
            ("d'0000-06-01T00:00:00Z'", "0000-06-01T00:00:00Z"),
            ("d'9999-12-31T23:59:59Z' + 1s + 500ms", "+10000-01-01T00:00:00.500Z"),
        ],
        ids=["year-0", "year-10000"],
    )
    async def test_out_of_range_datetime_reads_as_its_text(self, literal: str, expected: str) -> None:
        """#279: a datetime outside years 1-9999 reads as the server's RFC 3339 text, and the client keeps working."""
        _require_read_hook()
        async with embedded() as client:
            await _client.query(client, f"CREATE emb_read:one SET v = {literal} RETURN NONE;", {})
            assert (await EmbReadAny.objects().get("one")).v == expected
            assert await _client.query(client, f"RETURN <string> ({literal});", {}) == expected
            assert await _client.query(client, "RETURN 1;", {}) == 1


class TestTransactionsEmbeddedE2E:
    """AC-7, no server: the buffered strategy, as on 2.x; a conflicting pair ends committed (P4, spec M33)."""

    async def test_transaction_is_buffered_and_commits_together(self) -> None:
        async with embedded():
            async with SurrealDBConnectionManager.transaction() as tx:
                assert isinstance(tx, BufferedTransaction)
                await Person(id="a", name="A").save(tx=tx)
                await Person(id="b", name="B").save(tx=tx)
                assert await Person.objects().count() == 0  # buffered: nothing written yet
            assert sorted(p.id for p in await Person.objects().exec()) == ["a", "b"]

    async def test_an_exception_in_the_body_leaves_nothing(self) -> None:
        async with embedded():
            with pytest.raises(RuntimeError, match="boom"):
                async with SurrealDBConnectionManager.transaction() as tx:
                    await Person(id="a", name="A").save(tx=tx)
                    raise RuntimeError("boom")
            assert await Person.objects().count() == 0

    @pytest.mark.parametrize("age", [-1, "abc"], ids=["field-assert", "type-error"])
    async def test_a_caught_failed_statement_raises_at_exit_and_commits_nothing(self, age: int | str) -> None:
        """Issue #268: as on every strategy, a statement that fails — its error caught in the block — makes leaving
        the block raise, and nothing of the block is committed."""
        async with embedded() as client:
            await client.query(
                "DEFINE TABLE emb_tx_row SCHEMAFULL; DEFINE FIELD age ON emb_tx_row TYPE int ASSERT $value >= 0;"
            )
            with pytest.raises(SurrealDbError):
                async with SurrealDBConnectionManager.transaction() as tx:
                    await EmbTxRow(id="ok", age=1).save(tx=tx)
                    with contextlib.suppress(SurrealDbError):
                        await EmbTxRow(id="bad", age=age).save(tx=tx)
            assert await EmbTxRow.objects().count() == 0

    async def test_a_read_inside_the_transaction_raises_as_on_2x(self) -> None:
        async with embedded():
            with pytest.raises(SurrealDbError):
                async with SurrealDBConnectionManager.transaction() as tx:
                    await Person.objects(tx=tx).exec()

    async def test_a_conflicting_pair_ends_committed(self) -> None:
        """Both writers touch ``counter:c``: one of the two conflicts (M33) and ``retry_on_conflict`` retries it."""
        async with embedded() as client:
            await client.query("DEFINE TABLE counter SCHEMALESS; DEFINE TABLE mark SCHEMALESS;")
            counter = await Counter(id="c", n=0).save()

            @retry_on_conflict(max_retries=10)  # a budget that cannot run out in practice: M33 needs one retry
            async def writer(tag: str) -> str:
                async with SurrealDBConnectionManager.transaction() as tx:
                    await counter.atomic_increment("n", 1, tx=tx)  # both writers touch counter:c: the conflict
                    await Mark(id=tag, tag=tag).save(tx=tx)
                return tag

            assert await asyncio.gather(writer("a"), writer("b")) == ["a", "b"]
            assert await Mark.objects().count() == 2
            # The counter's final value is not asserted: 2.x isolation may lose an update (spec M24).


class TestComputedEmbeddedE2E:
    """AC-11 (D5), no server: the engine's error for an unparsable expression is the ORM's ``SurrealDbError``, as a
    server's is. SDK 3.0's engine raises the SDK's ``ValidationError``, as a server does (SDK 2.x: a bare
    ``RuntimeError``)."""

    async def test_an_invalid_expression_raises_one_orm_error(self) -> None:
        class EmbBroken(BaseSurrealModel):
            model_config = SurrealConfigDict(table_name="emb_broken")

            id: str | None = None
            oops: Computed[int] = computed("nope::missing(x)")

        async with embedded():
            with pytest.raises(SurrealDbError, match="DEFINE FIELD") as info:
                await EmbBroken.define_computed_fields()
            assert isinstance(info.value.__cause__, surrealdb.errors.ValidationError)


class TestSurrealKvPersistenceE2E:
    """AC-6, no server: a ``surrealkv://`` database outlives a close."""

    async def test_a_write_survives_close_connection(self, tmp_path: Path) -> None:
        async with embedded(f"surrealkv://{tmp_path / 'kv'}") as client:
            await Person(id="ada", name="Ada", age=36).save()
            del client  # the closed-client rule: the path is reopened below
            await SurrealDBConnectionManager.close_connection()
            assert not SurrealDBConnectionManager.is_connected()
            got = await Person.objects().get("ada")
            assert (got.name, got.age) == ("Ada", 36)


# --- Task 5: what the engine cannot do, refused before any request (spec §5.5 E1, E2, E4; AC-8, AC-9, AC-21) ---


class EmbWatched(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="emb_watched")

    id: str | None = None
    name: str = ""


class CfItem(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="cf_item")

    id: str | None = None
    name: str = ""


async def _take(stream: Any, count: int) -> list[Any]:
    """The next *count* events of *stream*, within five seconds."""
    events: list[Any] = []
    async with asyncio.timeout(5):
        while len(events) < count:
            events.append(await anext(stream))
    return events


async def _nothing_within(stream: Any, seconds: float = 0.3) -> None:
    """Assert *stream* yields nothing for *seconds* (a cancelled read loses nothing)."""
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(seconds):
            event = await anext(stream)
            pytest.fail(f"unexpected event {event.action} {event.record_id}")  # pragma: no cover


class TestUnsupportedEmbeddedE2E:
    """AC-8 (E1), the ``ephemeral_client`` part of AC-10 (E2), D19, no server: refused before a client is opened."""

    @staticmethod
    def _assert_e1(exc: BaseException) -> None:
        assert isinstance(exc, SurrealDbError)
        assert str(exc) == embedded_module.live_unsupported("mem://")
        assert "WebSocket" in str(exc)
        assert "embedded engine" in str(exc)

    @pytest.mark.parametrize(
        "start",
        [
            pytest.param(lambda: EmbWatched.objects().live().start(), id="live-start"),
            pytest.param(lambda: EmbWatched.objects().watch().start(), id="watch-start"),
            pytest.param(lambda: EmbWatched.objects().live(diff=True).start(), id="live-diff-start"),
        ],
    )
    async def test_a_live_query_is_refused_before_opening_the_engine(
        self, monkeypatch: pytest.MonkeyPatch, start: Callable[[], Coroutine[Any, Any, Any]]
    ) -> None:
        calls = _count_constructions(monkeypatch)
        try:
            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
            with pytest.raises(SurrealDbError) as info:
                await start()
            self._assert_e1(info.value)
            assert not SurrealDBConnectionManager.is_connected()
            assert _slot_client() is None
            assert calls == []
        finally:
            await SurrealDBConnectionManager.unset_connection()

    @pytest.mark.parametrize("build", ["live", "watch"])
    async def test_the_async_with_forms_are_refused(self, monkeypatch: pytest.MonkeyPatch, build: str) -> None:
        calls = _count_constructions(monkeypatch)
        try:
            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
            with pytest.raises(SurrealDbError) as info:
                async with getattr(EmbWatched.objects(), build)():
                    pytest.fail("a live query started on the embedded engine")  # pragma: no cover
            self._assert_e1(info.value)
            assert not SurrealDBConnectionManager.is_connected()
            assert calls == []
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_subscribe_live_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _count_constructions(monkeypatch)
        try:
            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
            with pytest.raises(SurrealDbError) as info:
                SurrealDBConnectionManager.subscribe_live(uuid.uuid4())
            self._assert_e1(info.value)
            assert not SurrealDBConnectionManager.is_connected()
            assert calls == []
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_kill_without_a_server_client_is_a_no_op(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """D19: ``kill()`` never refuses on an embedded URL, never opens the engine, never reaches it."""
        calls = _count_constructions(monkeypatch)
        kills = _record_calls(monkeypatch, "kill")
        try:
            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
            assert await SurrealDBConnectionManager.kill(uuid.uuid4()) is None
            assert not SurrealDBConnectionManager.is_connected()
            assert calls == []

            engine = await SurrealDBConnectionManager.get_client()  # the slot holds the engine now
            assert await SurrealDBConnectionManager.kill(uuid.uuid4()) is None
            assert _calls_of(kills, engine) == []
            assert _slot_client() is engine
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_ephemeral_client_is_refused_before_opening_anything(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _count_constructions(monkeypatch)
        try:
            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
            with pytest.raises(SurrealDbError) as info:
                async with SurrealDBConnectionManager.ephemeral_client():
                    pytest.fail("ephemeral_client() opened a second engine")  # pragma: no cover
            assert str(info.value) == embedded_module.ephemeral_unsupported("mem://")
            assert "second session" in str(info.value)
            assert "embedded engine" in str(info.value)
            assert not SurrealDBConnectionManager.is_connected()
            assert calls == []
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_refusals_leave_an_open_engine_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """With the engine already open, a refusal constructs no second client and the data stays."""
        async with embedded() as engine:
            await Person(id="ada", name="Ada").save()
            calls = _count_constructions(monkeypatch)
            with pytest.raises(SurrealDbError, match="second session"):
                async with SurrealDBConnectionManager.ephemeral_client():
                    pytest.fail("ephemeral_client() opened a second engine")  # pragma: no cover
            with pytest.raises(SurrealDbError, match="embedded engine"):
                await EmbWatched.objects().watch().start()
            assert calls == []
            assert _slot_client() is engine
            assert (await Person.objects().get("ada")).name == "Ada"

    def test_the_http_text_is_unchanged(self) -> None:
        """Spec §0.1: a non-WebSocket server URL keeps its v0.24.1 text, byte for byte."""
        with pytest.raises(SurrealDbError) as info:
            require_websocket("http://h:8000")
        assert str(info.value) == (
            "Live queries require a WebSocket connection (ws:// or wss://); the configured URL is "
            "'http://h:8000'. Call SurrealDBConnectionManager.set_connection() with a ws:// URL."
        )
        require_websocket("ws://h:8000/rpc")  # accepted
        require_websocket("wss://h")


class TestChangeFeedEmbeddedE2E:
    """AC-9 (D6), no server: change feeds work from now, from a cursor and, on the 4.0 engine of SDK 3.0, from a
    datetime."""

    async def test_from_now_then_from_the_cursor(self) -> None:
        async with embedded() as client:
            await client.query("DEFINE TABLE cf_item CHANGEFEED 1h;")
            stream = CfItem.objects().changes(poll_interval=0.05)
            await stream.start()
            item = await CfItem(id="a", name="first").save()
            await item.merge(name="second")

            created, updated = await _take(stream, 2)
            # A change feed records no creation: both entries are updates (changefeed.py, test_change_feeds.py).
            assert [created.action, updated.action] == [LiveAction.UPDATE, LiveAction.UPDATE]
            assert [created.record_id, updated.record_id] == ["cf_item:a", "cf_item:a"]
            assert (created.instance.name, updated.instance.name) == ("first", "second")
            cursor = stream.cursor
            assert cursor is not None
            stream.stop()

            await CfItem(id="b", name="third").save()
            resumed = CfItem.objects().changes(since=cursor, poll_interval=0.05)
            [event] = await _take(resumed, 1)
            assert (event.record_id, event.instance.name) == ("cf_item:b", "third")
            await _nothing_within(resumed)
            resumed.stop()

    @pytest.mark.parametrize(
        "since",
        [
            pytest.param(datetime.now(UTC) - timedelta(minutes=1), id="datetime"),
            pytest.param("2026-01-01T00:00:00Z", id="iso-string"),
        ],
    )
    async def test_a_datetime_position_reads_the_feed_on_the_4x_engine(self, since: datetime | str) -> None:
        """D23 (v0.50.0): the SDK 3.0 engine is a SurrealDB 4.0 core, which stamps its feed positions, so a datetime
        ``since`` reads the feed from that moment as on a 3.x or 4.x server; E4 no longer applies to it."""
        async with embedded() as client:
            await client.query("DEFINE TABLE cf_item CHANGEFEED 1h;")
            await CfItem(id="a", name="first").save()
            stream = CfItem.objects().changes(since=since, poll_interval=0.05)
            [event] = await _take(stream, 1)
            assert (event.record_id, event.instance.name) == ("cf_item:a", "first")
            stream.stop()


class TestKillAfterSwitchE2E:
    """AC-21 (D19), slot server (both lines): a live query started on a server and stopped once an embedded URL
    is configured is killed on its server client, not refused."""

    async def test_a_server_stream_is_killed_on_its_server_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings: dict[str, Any] = {
            "url": _ws_url(),
            "user": "root",
            "password": "root",
            "namespace": "ns",
            "database": "db",
        }
        try:
            async with orm_client("emb_watched") as server:
                await server.query("DEFINE TABLE emb_watched SCHEMALESS;", {})
                stream = await EmbWatched.objects().watch().start()
                live_id = stream.live_id
                assert live_id is not None
                killed: list[Any] = []
                real_kill = server.kill

                async def recording_kill(query_uuid: Any, *args: Any, **kwargs: Any) -> Any:
                    killed.append(query_uuid)
                    return await real_kill(query_uuid, *args, **kwargs)

                monkeypatch.setattr(server, "kill", recording_kill)
                SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")

                await stream.stop()

                assert killed == [live_id]
                assert stream.live_id is None
                assert _slot_client() is None  # the KILL did not open the engine
                SurrealDBConnectionManager.set_connection(**settings)
        finally:
            await SurrealDBConnectionManager.unset_connection()

    async def test_a_server_stream_stopped_inside_embedded_database_is_killed_on_its_server_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        try:
            async with orm_client("emb_watched") as server:
                await server.query("DEFINE TABLE emb_watched SCHEMALESS;", {})
                stream = await EmbWatched.objects().watch().start()
                live_id = stream.live_id
                assert live_id is not None
                killed: list[Any] = []
                real_kill = server.kill

                async def recording_kill(query_uuid: Any, *args: Any, **kwargs: Any) -> Any:
                    killed.append(query_uuid)
                    return await real_kill(query_uuid, *args, **kwargs)

                monkeypatch.setattr(server, "kill", recording_kill)
                async with embedded_database() as engine:
                    assert engine is not server
                    assert SurrealDBConnectionManager.is_embedded()

                    await stream.stop()

                    assert killed == [live_id]
                    assert stream.live_id is None
                # The block put the server settings back, and the server client was neither closed nor replaced.
                assert SurrealDBConnectionManager.get_connection_string() == _ws_url()
                assert await SurrealDBConnectionManager.get_client() is server
                assert await _client.query(server, "RETURN 1;") == 1
        finally:
            await SurrealDBConnectionManager.unset_connection()


# ----------------------------------------------------------------------
# Authentication on the engine (spec §5.2.8, §6.3 invalidate, §6.6; AC-10, AC-22, AC-19's model-auth case)
# ----------------------------------------------------------------------


class EmbUser(AuthenticatedUserMixin, BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="emb_user", access_name="emb_user_access")

    id: str | None = None
    email: str
    password: str


class EmbRefreshUser(AuthenticatedUserMixin, BaseSurrealModel):
    """Only for E3 on ``refresh()``: the refusal comes before any request, so its access is never defined."""

    model_config = SurrealConfigDict(table_name="emb_refresh_user", access_name="emb_refresh_access", with_refresh=True)

    id: str | None = None
    email: str
    password: str


class EmbLocked(AuthenticatedUserMixin, BaseSurrealModel):
    """A record that cannot select itself: its signup succeeds and ``info()`` returns nothing (spec AC-22)."""

    model_config = SurrealConfigDict(table_name="emb_locked", access_name="emb_locked_access")

    id: str | None = None
    email: str
    password: str


class EmbMisfit(AuthenticatedUserMixin, BaseSurrealModel):
    """``EmbUser``'s table and access, with a required field its records lack: they do not fit this model."""

    model_config = SurrealConfigDict(table_name="emb_user", access_name="emb_user_access")

    id: str | None = None
    email: str
    password: str
    nickname: str


class EmbKeyed(AuthenticatedUserMixin, BaseSurrealModel):
    """#338: a user whose record id is its e-mail address (``primary_key``), on the engine — whose SurrealQL is 2.x's."""

    model_config = SurrealConfigDict(table_name="emb_keyed", access_name="emb_keyed_access", primary_key="email")

    email: str
    password: str


@contextlib.asynccontextmanager
async def _embedded_auth() -> AsyncIterator[Any]:
    """:func:`embedded` with ``EmbUser``'s access method and table defined by the in-process owner."""
    async with embedded() as client:
        await EmbUser.define_access()
        yield client


async def _define_locked(client: Any) -> None:
    await client.query("DEFINE TABLE emb_locked SCHEMALESS PERMISSIONS NONE;")
    await EmbLocked.define_access(with_table=False)


async def _is_owner(client: Any) -> bool:
    """Whether the shared session reads like the in-process owner: ``INFO FOR DB`` is refused to a record session.

    SurrealDB core 4.0 (SDK 3.0's engine) answers a record session's ``CREATE`` on a table it may not write with no
    row and no error, so a write no longer tells the two apart (v0.50.0).
    """
    try:
        await client.query("INFO FOR DB;")
    except Exception:
        return False
    return True


class TestAuthEmbeddedE2E:
    """AC-10, connection level (D14, D18), no server: the auth methods work on the engine, for the whole process;
    ``invalidate()`` returns the session to the in-process owner without signing anyone in."""

    async def test_signup_then_info_is_the_record(self) -> None:
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            tokens = await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            assert SurrealDBConnectionManager.get_session_token() == tokens.access
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "a@x"

    async def test_the_identity_is_process_wide(self) -> None:
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            me = await _in_new_loop(SurrealDBConnectionManager.info)
            assert me is not None
            assert me["email"] == "a@x"

    async def test_invalidate_returns_to_the_owner_without_the_configured_signin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The configured user is never signed in on the engine: back to the owner, SDK 3.0's engine signs in as the
        temporary owner user defined before the signup (v0.50.0, D17-a), then selects again."""
        async with embedded(user="root", password="root") as client:
            await client.query(_ACCOUNT_DDL)
            await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            assert not await _is_owner(client)
            calls = _record_calls(monkeypatch, "signin", "invalidate", "use", "close")
            await SurrealDBConnectionManager.invalidate()
            recorded = _calls_of(calls, client)
            assert [name for name, _ in recorded] == ["invalidate", "signin", "use"]
            assert recorded[1][1][0]["username"] == _OWNER
            assert recorded[2] == ("use", ("t", "t"))
            assert SurrealDBConnectionManager.get_session_token() is None
            assert await SurrealDBConnectionManager.info() is None
            assert await _is_owner(client)
            rows = await _client.query(client, "SELECT email FROM user;")
            assert [row["email"] for row in rows] == ["a@x"]
            # Selected and stamped: the next call takes the fast path, no second reset.
            assert await SurrealDBConnectionManager.get_client() is client
            assert len(_calls_of(calls, client)) == 3

    async def test_a_wrong_password_is_refused(self) -> None:
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            tokens = await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            with pytest.raises(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.signin(access="account", variables={"email": "a@x", "pass": "wrong"})
            assert SurrealDBConnectionManager.get_session_token() == tokens.access

    async def test_authenticate_resumes_the_record(self) -> None:
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            tokens = await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            await SurrealDBConnectionManager.invalidate()
            assert await SurrealDBConnectionManager.info() is None
            await SurrealDBConnectionManager.authenticate(tokens.access)
            assert SurrealDBConnectionManager.get_session_token() == tokens.access
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "a@x"

    async def test_a_database_user_signs_in(self) -> None:
        async with embedded() as client:
            await client.query("DEFINE USER viewer ON DATABASE PASSWORD 'pw' ROLES VIEWER;")
            tokens = await SurrealDBConnectionManager.signin(username="viewer", password="pw", namespace="t", database="t")
            assert isinstance(tokens, AuthTokens)
            assert tokens.access
            assert SurrealDBConnectionManager.get_session_token() == tokens.access
            await SurrealDBConnectionManager.invalidate()
            assert await _is_owner(client)

    async def test_a_failed_invalidate_changes_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            tokens = await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            failing = _failing(monkeypatch, "invalidate")
            with pytest.raises(SurrealDbConnectionError, match="to return to its owner session: boom") as info:
                await SurrealDBConnectionManager.invalidate()
            assert getattr(info.value, "retryable", None) is False
            failing[0] = False
            assert SurrealDBConnectionManager.get_session_token() == tokens.access
            assert await SurrealDBConnectionManager.get_client() is client
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "a@x"

    async def test_a_failed_reselection_keeps_the_engine(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """D18: the session is already the owner; the selection is marked stale instead of closing anything."""
        calls = _record_calls(monkeypatch, "use", "close")
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            await Person(id="ada", name="Ada").save()
            await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)
            await SurrealDBConnectionManager.signin(access="account", variables=_ACCOUNT)
            selections = len(_calls_of(calls, client, "use"))
            failing = _failing(monkeypatch, "use")
            with pytest.raises(SurrealDbAuthenticationError, match="restoring the configured identity") as info:
                await SurrealDBConnectionManager.invalidate()
            assert isinstance(info.value.__cause__, RuntimeError)
            assert _calls_of(calls, client, "close") == []
            assert SurrealDBConnectionManager.is_connected() is True
            assert _slot_client() is client
            assert SurrealDBConnectionManager.get_session_token() is None

            failing[0] = False
            assert await SurrealDBConnectionManager.get_client() is client
            assert len(_calls_of(calls, client, "use")) == selections + 1  # selected again
            assert await SurrealDBConnectionManager.info() is None
            assert (await Person.objects().get("ada")).name == "Ada"
            assert _calls_of(calls, client, "close") == []


class TestModelAuthEmbeddedE2E:
    """AC-10, model level (D4, D17), and AC-19's model-auth case, no server: ``bind=False`` is refused (E3);
    ``bind=True`` signs the shared session in."""

    @pytest.mark.parametrize(
        ("call", "model", "label"),
        [
            pytest.param(lambda: EmbUser.signup(email="b@x", password="p"), "EmbUser", "signup", id="signup"),
            pytest.param(lambda: EmbUser.signin(email="b@x", password="p"), "EmbUser", "signin", id="signin"),
            pytest.param(lambda: EmbUser.authenticate("a-token"), "EmbUser", "authenticate", id="authenticate"),
            pytest.param(lambda: EmbRefreshUser.refresh("a-refresh-token"), "EmbRefreshUser", "refresh", id="refresh"),
        ],
    )
    async def test_bind_false_is_refused_with_e3(
        self, monkeypatch: pytest.MonkeyPatch, call: Callable[[], Coroutine[Any, Any, Any]], model: str, label: str
    ) -> None:
        async with _embedded_auth() as client:
            urls = _count_constructions(monkeypatch)
            calls = _record_calls(monkeypatch, "signup", "signin", "authenticate", "info", "invalidate")
            with pytest.raises(SurrealDbError) as info:
                await call()
            exc = info.value
            assert type(exc) is SurrealDbError
            assert str(exc) == embedded_module.model_auth_unsupported(model, label, "mem://")
            assert "bind=True" in str(exc)
            assert "embedded engine" in str(exc)
            assert urls == []
            assert _calls_of(calls, client) == []
            assert SurrealDBConnectionManager.get_session_token() is None

    async def test_signup_with_bind_signs_the_shared_session_in(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async with _embedded_auth() as client:
            urls = _count_constructions(monkeypatch)
            result = await EmbUser.signup(email="b@x", password="p", bind=True)
            assert isinstance(result.user, EmbUser)
            assert result.user.id is not None
            assert result.user.email == "b@x"
            assert result.user.password != "p"  # the stored hash
            assert SurrealDBConnectionManager.get_session_token() == result.tokens.access
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "b@x"
            assert urls == []
            assert await SurrealDBConnectionManager.get_client() is client

    async def test_a_primary_key_signs_up_on_its_key(self) -> None:
        """#338: the servers' statement — ``CREATE emb_keyed SET id = $email, …`` — on the engine too (SurrealDB 2.x
        SurrealQL), and the record id is the key."""
        async with embedded() as client:
            applied = await EmbKeyed.define_access()
            assert applied == EmbKeyed.access_ddl()
            assert "SIGNUP ( CREATE emb_keyed SET id = $email, email = $email, " in applied[-1]
            result = await EmbKeyed.signup(email="k:x", password="p", bind=True)
            assert result.user.email == "k:x"
            assert await _client.query(client, "SELECT VALUE id FROM emb_keyed;") == [RecordID("emb_keyed", "k:x")]
            signed_in = await EmbKeyed.signin(email="k:x", password="p", bind=True)
            assert signed_in.user.email == "k:x"

    async def test_signin_with_bind_after_invalidate(self) -> None:
        async with _embedded_auth():
            created = await EmbUser.signup(email="b@x", password="p", bind=True)
            await SurrealDBConnectionManager.invalidate()
            assert await SurrealDBConnectionManager.info() is None
            result = await EmbUser.signin(email="b@x", password="p", bind=True)
            assert isinstance(result.user, EmbUser)
            assert result.user.get_id() == created.user.get_id()
            assert SurrealDBConnectionManager.get_session_token() == result.tokens.access
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "b@x"

    async def test_authenticate_with_bind_makes_one_sdk_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async with _embedded_auth() as client:
            created = await EmbUser.signup(email="b@x", password="p", bind=True)
            await SurrealDBConnectionManager.invalidate()
            calls = _record_calls(monkeypatch, "authenticate")
            me = await EmbUser.authenticate(created.tokens.access, bind=True)
            assert isinstance(me, EmbUser)
            assert me.get_id() == created.user.get_id()
            assert _calls_of(calls, client) == [("authenticate", (created.tokens.access,))]
            assert SurrealDBConnectionManager.get_session_token() == created.tokens.access
            assert SurrealDBConnectionManager.get_refresh_token() is None
            info = await SurrealDBConnectionManager.info()
            assert info is not None
            assert info["email"] == "b@x"

    async def test_a_wrong_password_with_bind_keeps_the_stored_session(self) -> None:
        async with _embedded_auth() as client:
            created = await EmbUser.signup(email="b@x", password="p", bind=True)
            with pytest.raises(SurrealDbAuthenticationError):
                await EmbUser.signin(email="b@x", password="wrong", bind=True)
            assert SurrealDBConnectionManager.get_session_token() == created.tokens.access
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "b@x"
            assert await SurrealDBConnectionManager.get_client() is client

    async def test_a_wrong_password_with_bind_as_owner_stays_the_owner(self) -> None:
        async with _embedded_auth() as client:
            await EmbUser.signup(email="b@x", password="p", bind=True)
            await SurrealDBConnectionManager.invalidate()
            with pytest.raises(SurrealDbAuthenticationError):
                await EmbUser.signin(email="b@x", password="wrong", bind=True)
            assert SurrealDBConnectionManager.get_session_token() is None
            assert await SurrealDBConnectionManager.info() is None
            assert await _is_owner(client)

    async def test_a_refused_token_with_bind_keeps_the_stored_session(self) -> None:
        async with _embedded_auth():
            created = await EmbUser.signup(email="b@x", password="p", bind=True)
            with pytest.raises(SurrealDbAuthenticationError):
                await EmbUser.authenticate("not-a-jwt", bind=True)
            assert SurrealDBConnectionManager.get_session_token() == created.tokens.access
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "b@x"

    @pytest.mark.parametrize("credentials", [False, True], ids=["no-credentials", "credentials"])
    async def test_a_refused_url_gets_e11(self, monkeypatch: pytest.MonkeyPatch, credentials: bool) -> None:
        """AC-19: model auth reports a URL the SDK refuses with E11, before anything is constructed."""
        urls = _count_constructions(monkeypatch)
        try:
            _set_refused("rocksdb:///x", credentials=credentials)
            for call in (
                lambda: EmbUser.signin(email="b@x", password="p"),
                lambda: EmbUser.signin(email="b@x", password="p", bind=True),
                lambda: EmbUser.authenticate("a-token"),
            ):
                with pytest.raises(SurrealDbConnectionError) as info:
                    await call()
                _assert_e11(info.value, rocksdb=True)
            assert urls == []
        finally:
            await SurrealDBConnectionManager.unset_connection()


class TestFailedBindEmbeddedE2E:
    """AC-22 (D17), no server: a failed ``bind=True`` checks the record before adopting the token and puts the
    previous session back, so the process never keeps running as the refused user."""

    async def test_as_owner_the_session_stays_the_owner(self) -> None:
        async with embedded() as client:
            await _define_locked(client)
            with pytest.raises(SurrealDbAuthenticationError, match="no record"):
                await EmbLocked.signup(email="l@x", password="p", bind=True)
            assert SurrealDBConnectionManager.get_session_token() is None
            assert await SurrealDBConnectionManager.info() is None
            assert await _is_owner(client)
            rows = await _client.query(client, "SELECT email FROM emb_locked;")
            assert [row["email"] for row in rows] == ["l@x"]  # the signup ran: only the bind was undone

    async def test_a_stored_record_session_is_put_back(self) -> None:
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            await _define_locked(client)
            t1 = (await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)).access
            with pytest.raises(SurrealDbAuthenticationError, match="no record"):
                await EmbLocked.signup(email="l@x", password="p", bind=True)
            assert SurrealDBConnectionManager.get_session_token() == t1
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "a@x"

    async def test_the_restore_resets_the_session_to_the_stored_identity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Owner, selection, then the stored token — on the same engine, nothing closed or reopened."""
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            await _define_locked(client)
            t1 = (await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)).access
            urls = _count_constructions(monkeypatch)
            calls = _record_calls(monkeypatch, "signup", "info", "invalidate", "use", "authenticate", "close")
            with pytest.raises(SurrealDbAuthenticationError, match="no record"):
                await EmbLocked.signup(email="l@x", password="p", bind=True)
            assert [name for name, _ in _calls_of(calls, client)] == ["signup", "info", "invalidate", "use", "authenticate"]
            assert _calls_of(calls, client, "authenticate") == [("authenticate", (t1,))]
            assert urls == []
            assert _slot_client() is client

    async def test_a_cancelled_exchange_puts_the_session_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async with _embedded_auth() as client:
            await client.query(_ACCOUNT_DDL)
            t1 = (await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)).access
            real_info = AsyncEmbeddedSurrealConnection.info

            async def cancelled_info(self: Any) -> Any:
                monkeypatch.setattr(AsyncEmbeddedSurrealConnection, "info", real_info)  # once
                raise asyncio.CancelledError()

            monkeypatch.setattr(AsyncEmbeddedSurrealConnection, "info", cancelled_info)
            with pytest.raises(asyncio.CancelledError):
                await EmbUser.signup(email="b@x", password="p", bind=True)
            assert SurrealDBConnectionManager.get_session_token() == t1
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "a@x"

    async def test_a_failed_restore_is_logged_and_retried_by_the_next_call(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        async with embedded() as client:
            await client.query(_ACCOUNT_DDL)
            await _define_locked(client)
            t1 = (await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)).access
            failing = _failing(monkeypatch, "use")
            with (
                caplog.at_level(logging.WARNING, logger="surreal_orm_lite.model_auth"),
                pytest.raises(SurrealDbAuthenticationError, match="no record"),
            ):
                await EmbLocked.signup(email="l@x", password="p", bind=True)
            warnings = [record for record in caplog.records if record.name == "surreal_orm_lite.model_auth"]
            assert [record.levelno for record in warnings] == [logging.WARNING]
            assert warnings[0].getMessage() == (
                "EmbLocked.signup() failed and the previous embedded session could not be restored "
                "(SurrealDbConnectionError); the next get_client() retries"
            )
            assert t1 not in caplog.text
            assert _slot_client() is client

            failing[0] = False
            assert await SurrealDBConnectionManager.get_client() is client
            assert SurrealDBConnectionManager.get_session_token() == t1
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "a@x"

    async def test_an_authenticate_whose_record_does_not_fit_the_model_stays_the_owner(self) -> None:
        """As on a server, ``authenticate(token, bind=True)`` adopts the token only once it resolved to an
        instance: a record that does not fit the model leaves the session as it was."""
        async with _embedded_auth() as client:
            created = await EmbUser.signup(email="b@x", password="p", bind=True)
            await SurrealDBConnectionManager.invalidate()
            with pytest.raises(SurrealDbError, match="does not fit the model") as raised:
                await EmbMisfit.authenticate(created.tokens.access, bind=True)
            assert "The shared session keeps its previous identity" in str(raised.value)
            assert SurrealDBConnectionManager.get_session_token() is None
            assert await SurrealDBConnectionManager.info() is None
            assert await _is_owner(client)

    async def test_an_authenticate_whose_record_does_not_fit_the_model_puts_the_stored_session_back(self) -> None:
        async with _embedded_auth() as client:
            await client.query(_ACCOUNT_DDL)
            t1 = (await SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT)).access
            other = await EmbUser.signup(email="b@x", password="p", bind=True)
            await SurrealDBConnectionManager.authenticate(t1)
            with pytest.raises(SurrealDbError, match="does not fit the model") as raised:
                await EmbMisfit.authenticate(other.tokens.access, bind=True)
            assert "The shared session keeps its previous identity" in str(raised.value)
            assert SurrealDBConnectionManager.get_session_token() == t1
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "a@x"

    async def test_a_signin_whose_record_does_not_fit_the_model_leaves_the_session_signed_in(self) -> None:
        """As on a server, a ``signin(bind=True)`` exchange that succeeded stays bound when the record does not fit
        the model, and the error says so."""
        async with _embedded_auth():
            await EmbUser.signup(email="b@x", password="p", bind=True)
            await SurrealDBConnectionManager.invalidate()
            with pytest.raises(SurrealDbError, match="does not fit the model") as raised:
                await EmbMisfit.signin(email="b@x", password="p", bind=True)
            assert "The shared session is now signed in as that record" in str(raised.value)
            assert SurrealDBConnectionManager.get_session_token() is not None
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "b@x"

    async def test_the_error_quotes_no_value_of_the_record(self) -> None:
        """As on a server, the error names the fields that do not fit and Pydantic's error codes, and quotes no
        value from the record."""
        async with _embedded_auth():
            created = await EmbUser.signup(email="b@x", password="p", bind=True)
            await SurrealDBConnectionManager.invalidate()
            with pytest.raises(SurrealDbError, match="does not fit the model") as raised:
                await EmbMisfit.signin(email="b@x", password="p", bind=True)
            message = str(raised.value)
            assert "(nickname: missing)" in message
            assert "b@x" not in message and created.user.password not in message
            assert str(created.user.get_id()) not in message


# ----------------------------------------------------------------------
# v0.50.0: the SDK 3.0 engine — SurrealDB core 4.0, an optional extra, and its owner session
# (spec §5.7, D17-a with C6, D23; AC-12, AC-20)
# ----------------------------------------------------------------------

#: The temporary owner user of an in-memory engine (D17-a), and the one statement that defines it (M28-b, C6): plain,
#: never ``OVERWRITE`` or ``IF NOT EXISTS``. The secret is 43 URL-safe characters.
_OWNER = "__surreal_orm_lite_owner"
_DEFINE_OWNER = re.compile(
    r"DEFINE USER __surreal_orm_lite_owner ON ROOT PASSWORD '[A-Za-z0-9_-]{43}' ROLES OWNER DURATION FOR SESSION NONE"
)
_REMOVE_OWNER = "REMOVE USER __surreal_orm_lite_owner ON ROOT"
_SECRET = re.compile(r"PASSWORD '([A-Za-z0-9_-]{43})'")

#: The fixed texts of the owner-user errors (C6): they never quote a statement, an SDK error or the secret.
_DEFINE_FAILED = (
    "The embedded engine could not define its temporary owner user (a user named __surreal_orm_lite_owner already "
    "exists, or the engine refused it); the session was not changed."
)
_SIGNIN_FAILED = "The embedded engine could not sign back in as its temporary owner user."
_REMOVE_FAILED = "The embedded engine could not remove its temporary owner user."
_EXTRA_MISSING = "The embedded engine needs the optional extension: pip install 'surreal-orm-lite[embedded]'"


def _spy_queries(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every SurrealQL text sent through the call frontier's ``_client.query()``, then sent as usual. A password literal
    is kept as written: the tests that read it mask it themselves."""
    sent: list[str] = []
    real = _client.query

    async def spy(client: Any, sql: str, variables: Any = None, **kwargs: Any) -> Any:
        sent.append(sql)
        return await real(client, sql, variables, **kwargs)

    monkeypatch.setattr(_client, "query", spy)
    return sent


def _user_statements(sent: list[str]) -> list[str]:
    """The ``DEFINE USER``/``REMOVE USER`` statements among *sent*, each secret masked."""
    return [_SECRET.sub("PASSWORD '<secret>'", sql) for sql in sent if re.search(r"\b(DEFINE|REMOVE) USER\b", sql)]


async def _root_users(client: Any) -> set[str]:
    """The root users of the engine (``INFO FOR ROOT``): only the owner may read them."""
    info = await _client.query(client, "INFO FOR ROOT;")
    return set(info["users"])


async def _assert_not_anonymous(client: Any) -> None:
    """No path leaves an anonymous session (spec §5.7): a plain ``RETURN`` and a ``SELECT`` on a table are answered
    (``person``: the test saved a ``Person`` first)."""
    assert await _client.query(client, "RETURN 1;") == 1
    await _client.query(client, "SELECT * FROM person;")


def _run_without_the_engine(script: str, tmp_path: Path) -> Any:
    """Run *script* in a new interpreter where ``surrealdb_embedded`` cannot be imported (the extra not installed)."""
    import subprocess
    import textwrap

    blocker = textwrap.dedent(
        """
        import sys

        class _Block:
            def find_spec(self, name, path=None, target=None):
                if name == "surrealdb_embedded" or name.startswith("surrealdb_embedded."):
                    raise ImportError(f"blocked: {name}")
                return None

        sys.meta_path.insert(0, _Block())
        """
    )
    path = tmp_path / "without_engine.py"
    path.write_text(blocker + textwrap.dedent(script))
    return subprocess.run([sys.executable, str(path)], capture_output=True, text=True, timeout=120, cwd=tmp_path)


class TestEmbeddedExtra:
    """AC-12 (spec §5.7): the engine is the optional extra ``surreal-orm-lite[embedded]``. Without it, importing the ORM
    and its testing helpers works, and opening an embedded URL raises one clear error naming the extra."""

    def test_without_the_engine_opening_names_the_extra(self, tmp_path: Path) -> None:
        result = _run_without_the_engine(
            f"""
            import asyncio
            import surreal_orm_lite.testing
            from surreal_orm_lite import SurrealDBConnectionManager
            from surreal_orm_lite.exceptions import SurrealDbConnectionError
            from surreal_orm_lite.testing import embedded_database

            EXPECTED = {_EXTRA_MISSING!r}

            async def main():
                for url in ("mem://", "memory", "surrealkv://{tmp_path / "kv"}"):
                    SurrealDBConnectionManager.set_connection(url=url, namespace="t", database="t")
                    try:
                        await SurrealDBConnectionManager.get_client()
                    except SurrealDbConnectionError as exc:
                        assert str(exc) == EXPECTED, str(exc)
                        assert exc.retryable is False
                    else:
                        raise AssertionError(url)
                    finally:
                        await SurrealDBConnectionManager.unset_connection()
                try:
                    async with embedded_database():
                        raise AssertionError("opened")
                except SurrealDbConnectionError as exc:
                    assert str(exc) == EXPECTED, str(exc)
                assert SurrealDBConnectionManager.get_connection_string() is None
                print("ok")

            asyncio.run(main())
            """,
            tmp_path,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "ok", result.stderr

    def test_without_the_engine_the_fixture_names_the_extra(self, tmp_path: Path) -> None:
        (tmp_path / "test_uses_the_fixture.py").write_text(
            "async def test_it(surreal_db):\n    raise AssertionError('opened')\n"
        )
        result = _run_without_the_engine(
            f"""
            import sys
            import pytest

            sys.exit(pytest.main([
                {str(tmp_path / "test_uses_the_fixture.py")!r}, "-p", "surreal_orm_lite.testing.pytest_plugin",
                "-p", "no:cacheprovider", "-p", "no:randomly", "-o", "asyncio_mode=auto", "--no-cov", "-q",
                "--rootdir", {str(tmp_path)!r}, "-c", "/dev/null",
            ]))
            """,
            tmp_path,
        )
        assert result.returncode == 1, result.stdout + result.stderr
        assert _EXTRA_MISSING in result.stdout, result.stdout
        assert "1 error" in result.stdout, result.stdout


class EmbArticle(BaseSurrealModel):
    model_config = SurrealConfigDict(
        table_name="emb_article",
        indexes=[
            Index("emb_article_title", "title", search_analyzer=Analyzer("emb_english", ["blank"], ["lowercase"]), bm25=True)
        ],
    )

    id: str | None = None
    title: str


class EmbFreeform(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="emb_freeform", schema_mode=SchemaMode.SCHEMAFULL)

    id: str | None = None
    data: Any = None


class EmbPost(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="emb_post")

    id: str | None = None
    title: str
    author: Any = None


class TestEmbeddedEngineLineE2E:
    """D23 (spec §5.7): the SDK 3.0 engine is SurrealDB core 4.0, so every embedded URL takes the ORM's 4.x branches."""

    async def test_the_engine_is_the_4x_line(self) -> None:
        async with embedded() as client:
            version = str(await client.version())
            assert re.fullmatch(r"surrealdb-4\.\d+\.\d+.*", version), version
            assert await _client.query(client, "RETURN type::is_string('');") is True

    async def test_a_fulltext_index_takes_the_fulltext_keyword(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``model_base`` (``fulltext_keyword()``): ``FULLTEXT``, which a 2.x core refused, not ``SEARCH``."""
        async with embedded():
            sent = _spy_queries(monkeypatch)
            applied = await EmbArticle.define_indexes()
            assert any("FULLTEXT ANALYZER `emb_english` BM25" in statement for statement in applied), applied
            assert not any(" SEARCH ANALYZER" in statement for statement in [*applied, *sent])
            await EmbArticle(id="a", title="Hello world").save()
            assert await EmbArticle.objects().count() == 1

    async def test_an_any_column_on_a_schemafull_table_is_not_flexible(self) -> None:
        """``model_base`` (``before_3``): no ``FLEXIBLE`` on an ``any`` column, and the engine keeps an object in it."""
        async with embedded():
            applied = await EmbFreeform.define_table()
            assert "SCHEMAFULL" in applied
            assert "FLEXIBLE" not in applied, applied
            await EmbFreeform(id="f", data={"x": 1, "y": [1, 2]}).save()
            assert (await EmbFreeform.objects().get("f")).data == {"x": 1, "y": [1, 2]}

    async def test_an_async_event_is_defined(self) -> None:
        """``schema`` (``ensure_async_events_supported``): an ``ASYNC`` event is left to the engine, which runs it."""
        async with embedded():
            event = Event(
                "emb_notify", when="$event = 'CREATE'", then="CREATE emb_outbox SET at = time::now()", async_mode=True
            )
            statement = await SurrealDBConnectionManager.define_event(event, "person")
            assert " ASYNC" in statement

    async def test_the_removal_of_an_analyzer_in_use_is_left_to_the_engine(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``search`` (``apply_analyzer_removal``): no ``INFO`` reads before the statement; the engine refuses it."""
        async with embedded():
            await EmbArticle.define_indexes()
            sent = _spy_queries(monkeypatch)
            with pytest.raises(SurrealDbError):
                await SurrealDBConnectionManager.remove_analyzer("emb_english")
            assert not any(sql.lstrip().upper().startswith("INFO") for sql in sent), sent

    async def test_fetch_and_version_on_a_versioned_store(self, tmp_path: Path) -> None:
        """``query_set`` (FETCH under ``as_of()``) and ``time_travel`` (``VERSION``): no refusal below 3, the history
        is read with the link fetched."""
        async with embedded(f"surrealkv+versioned://{tmp_path / 'kv'}") as client:
            await Person(id="ada", name="Ada").save()
            await EmbPost(id="p", title="t", author=RecordID("person", "ada")).save()
            moment = await _now(client)
            [post] = await EmbPost.objects().fetch("author").as_of(moment).exec()
            assert post.author == {"id": RecordID("person", "ada"), "name": "Ada", "age": 0}
            del client

    @pytest.mark.parametrize("url", ["mem://", "memory"])
    async def test_the_in_memory_urls_open_the_engine(self, url: str) -> None:
        assert is_embedded_url(url)
        assert embedded_module.is_memory_url(url)
        async with embedded(url) as client:
            assert type(client).__name__ == "AsyncEmbeddedSurrealConnection"
            await Person(id="ada", name="Ada").save()
            assert (await Person.objects().get("ada")).name == "Ada"


class TestEmbeddedOwnerE2E:
    """AC-20 (D17-a with C6), no server unless named: the engine's session starts as the in-process owner, and the ORM
    tracks whether it still is. A failed exchange leaves it the owner and sends no ``invalidate()``; back to the owner
    after a successful one, an in-memory engine signs in as a temporary owner user it defined, a file-backed engine is
    reopened. No path leaves an anonymous session."""

    async def test_a_failed_bind_sends_no_invalidate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async with _embedded_auth() as client:
            await Person(id="ada", name="Ada").save()
            calls = _record_calls(monkeypatch, "invalidate", "close", "connect")
            with pytest.raises(SurrealDbAuthenticationError):
                await EmbUser.signin(email="nobody@x", password="p", bind=True)
            assert _calls_of(calls, client) == []
            assert (await Person.objects().get("ada")).name == "Ada"
            assert await _is_owner(client)
            await _assert_not_anonymous(client)

    async def test_another_database_as_the_owner_sends_no_invalidate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async with embedded() as client:
            await Person(id="ada", name="Ada").save()
            calls = _record_calls(monkeypatch, "invalidate", "use")
            SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="other")
            assert await SurrealDBConnectionManager.get_client() is client
            assert _calls_of(calls, client) == [("use", ("t", "other"))]
            assert await _client.query(client, "RETURN session::db();") == "other"
            assert await Person.objects().count() == 0
            await Person(id="bob", name="Bob").save()
            await _assert_not_anonymous(client)

    @pytest.mark.parametrize("url", ["mem://", "memory"])
    async def test_invalidate_after_a_record_signup_returns_to_the_owner(
        self, url: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with embedded(url) as client:
            await EmbUser.define_access()
            await Person(id="ada", name="Ada").save()
            sent = _spy_queries(monkeypatch)
            await EmbUser.signup(email="b@x", password="p", bind=True)
            assert not await _is_owner(client)
            await SurrealDBConnectionManager.invalidate()
            assert await _is_owner(client)
            assert SurrealDBConnectionManager.get_session_token() is None
            assert await SurrealDBConnectionManager.info() is None
            assert (await Person.objects().get("ada")).name == "Ada"
            assert [row["email"] for row in await _client.query(client, "SELECT email FROM emb_user;")] == ["b@x"]
            assert _OWNER not in await _root_users(client)
            statements = _user_statements(sent)
            assert statements == [
                "DEFINE USER __surreal_orm_lite_owner ON ROOT PASSWORD '<secret>' ROLES OWNER DURATION FOR SESSION NONE",
                _REMOVE_OWNER,
            ]
            await _assert_not_anonymous(client)

    async def test_the_statement_sent_is_the_plain_define(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """C6: exactly M28-b's statement, one fresh secret per definition."""
        async with _embedded_auth():
            sent = _spy_queries(monkeypatch)
            await EmbUser.signup(email="b@x", password="p", bind=True)
            await SurrealDBConnectionManager.invalidate()
            await EmbUser.signin(email="b@x", password="p", bind=True)
            await SurrealDBConnectionManager.invalidate()
            defines = [sql for sql in sent if sql.startswith("DEFINE USER")]
            assert len(defines) == 2
            assert all(_DEFINE_OWNER.fullmatch(sql) for sql in defines), defines
            first, second = (_SECRET.search(sql) for sql in defines)
            assert first is not None and second is not None
            assert first.group(1) != second.group(1)

    async def test_a_failed_exchange_leaves_no_owner_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async with _embedded_auth() as client:
            await Person(id="ada", name="Ada").save()
            sent = _spy_queries(monkeypatch)
            with pytest.raises(SurrealDbAuthenticationError):
                await EmbUser.signin(email="nobody@x", password="p", bind=True)
            assert _user_statements(sent) == [
                "DEFINE USER __surreal_orm_lite_owner ON ROOT PASSWORD '<secret>' ROLES OWNER DURATION FOR SESSION NONE",
                _REMOVE_OWNER,
            ]
            assert _OWNER not in await _root_users(client)
            assert await _is_owner(client)
            await _assert_not_anonymous(client)

    async def test_while_signed_in_the_owner_user_exists_and_a_record_cannot_read_it(self) -> None:
        async with _embedded_auth() as client:
            await EmbUser.signup(email="b@x", password="p", bind=True)
            with pytest.raises(Exception):  # noqa: B017 - a record user may not read the root users
                await _client.query(client, "INFO FOR ROOT;")
            await SurrealDBConnectionManager.invalidate()
            assert await _root_users(client) == set()

    async def test_surrealkv_reopens_to_the_owner(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        async with embedded(f"surrealkv://{tmp_path / 'kv'}") as client:
            await EmbUser.define_access()
            await Person(id="ada", name="Ada").save()
            sent = _spy_queries(monkeypatch)
            calls = _record_calls(monkeypatch, "invalidate", "close", "connect", "use")
            await EmbUser.signup(email="b@x", password="p", bind=True)
            assert not await _is_owner(client)
            await SurrealDBConnectionManager.invalidate()
            assert _calls_of(calls, client) == [("close", ()), ("connect", ()), ("use", ("t", "t"))]
            assert _user_statements(sent) == []
            assert _slot_client() is client
            assert await _is_owner(client)
            assert await SurrealDBConnectionManager.info() is None
            assert (await Person.objects().get("ada")).name == "Ada"
            assert [row["email"] for row in await _client.query(client, "SELECT email FROM emb_user;")] == ["b@x"]
            await _assert_not_anonymous(client)
            del client

    async def test_a_server_url_never_defines_a_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """C6: on a remote URL the ORM signs in itself and never defines a user."""
        sent = _spy_queries(monkeypatch)
        SurrealDBConnectionManager.set_connection(_ws_url(), "root", "root", "ns", "db")
        try:
            await SurrealDBConnectionManager.signin(username="root", password="root")
            await SurrealDBConnectionManager.invalidate()
            assert await _client.query(await SurrealDBConnectionManager.get_client(), "RETURN 1;") == 1
        finally:
            await SurrealDBConnectionManager.unset_connection()
        assert _user_statements(sent) == []

    async def test_a_user_the_application_defined_is_left_intact(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """C6: the name is taken: the exchange raises before any sign-in is sent, and that user is never removed."""
        async with _embedded_auth() as client:
            await Person(id="ada", name="Ada").save()
            await _client.query(client, f"DEFINE USER {_OWNER} ON ROOT PASSWORD 'app-password' ROLES OWNER;")
            sent = _spy_queries(monkeypatch)
            calls = _record_calls(monkeypatch, "signin", "signup", "authenticate", "invalidate")
            for call in (
                lambda: EmbUser.signup(email="b@x", password="p", bind=True),
                lambda: SurrealDBConnectionManager.signin(username="anyone", password="p"),
            ):
                with pytest.raises(SurrealDbConnectionError) as info:
                    await call()
                exc = info.value
                assert str(exc) == _DEFINE_FAILED
                assert exc.__cause__ is None
                assert exc.__context__ is None
                assert getattr(exc, "retryable", None) is False
            assert _calls_of(calls, client) == []
            assert not any(sql.startswith("REMOVE USER") for sql in sent)
            assert await _is_owner(client)
            await _assert_not_anonymous(client)
            assert _OWNER in await _root_users(client)
            await client.signin({"username": _OWNER, "password": "app-password"})  # still its own password

    @pytest.mark.parametrize("step", ["define", "signin", "remove"])
    async def test_a_forced_failure_never_shows_the_secret(
        self, step: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """C6: an SDK error quoting the secret, at ``DEFINE USER``, the owner ``signin`` or ``REMOVE USER``, becomes a
        fixed-text error with neither ``__cause__`` nor ``__context__``, and nothing is logged with the secret."""
        secrets_seen: list[str] = []
        real_query = _client.query
        real_signin = AsyncEmbeddedSurrealConnection.signin
        armed = [False]

        def leak(text: str) -> Exception:
            return surrealdb.errors.InternalError("Internal", f"refused: {text}")

        async def query(client: Any, sql: str, variables: Any = None, **kwargs: Any) -> Any:
            found = _SECRET.search(sql)
            if found:
                secrets_seen.append(found.group(1))
            if armed[0] and step == "define" and sql.startswith("DEFINE USER"):
                raise leak(sql)
            if armed[0] and step == "remove" and sql.startswith("REMOVE USER"):
                raise leak(f"{sql} {secrets_seen[-1]}")
            return await real_query(client, sql, variables, **kwargs)

        async def signin(self: Any, credentials: Any) -> Any:
            if armed[0] and step == "signin" and credentials.get("username") == _OWNER:
                raise surrealdb.errors.ValidationError("Validation", f"bad {credentials['password']}")
            return await real_signin(self, credentials)

        monkeypatch.setattr(_client, "query", query)
        monkeypatch.setattr(AsyncEmbeddedSurrealConnection, "signin", signin)
        with caplog.at_level(logging.DEBUG, logger="surreal_orm_lite"):
            async with _embedded_auth() as client:
                await Person(id="ada", name="Ada").save()
                if step == "define":
                    armed[0] = True
                    with pytest.raises(SurrealDbConnectionError) as info:
                        await EmbUser.signup(email="b@x", password="p", bind=True)
                    expected = _DEFINE_FAILED
                else:
                    await EmbUser.signup(email="b@x", password="p", bind=True)
                    armed[0] = True
                    with pytest.raises(SurrealDbConnectionError) as info:
                        await SurrealDBConnectionManager.invalidate()
                    expected = _SIGNIN_FAILED if step == "signin" else _REMOVE_FAILED
                armed[0] = False
                exc = info.value
                assert str(exc) == expected
                assert exc.__cause__ is None
                assert exc.__context__ is None
                assert getattr(exc, "retryable", None) is False
                assert secrets_seen
                for secret in secrets_seen:
                    for text in (str(exc), repr(exc), repr(exc.__cause__), repr(exc.__context__), caplog.text):
                        assert secret not in text
                # The next call retries the same path: never an anonymous session, the data intact, no user left.
                again = await SurrealDBConnectionManager.get_client()
                assert again is client
                await _assert_not_anonymous(client)
                assert await _is_owner(client)
                assert (await Person.objects().get("ada")).name == "Ada"
                assert _OWNER not in await _root_users(client)


def _slow_info(monkeypatch: pytest.MonkeyPatch, delays: list[float]) -> asyncio.Event:
    """Make the embedded client's ``info()`` wait ``delays[n]`` seconds on its n-th call (then none), so that two
    concurrent exchanges interleave unless something serialises them.

    :return: an event set when ``info()`` is first called: a call made once it is set lands inside that exchange.
    """
    real_info = AsyncEmbeddedSurrealConnection.info
    pending = list(delays)
    entered = asyncio.Event()

    async def slow_info(self: Any) -> Any:
        entered.set()
        await asyncio.sleep(pending.pop(0) if pending else 0.0)
        return await real_info(self)

    monkeypatch.setattr(AsyncEmbeddedSurrealConnection, "info", slow_info)
    return entered


class TestConcurrentBindEmbeddedE2E:
    """D17 under concurrency, no server: concurrent ``bind=True`` exchanges on the one shared session, and the
    connection-level identity methods that hold it too, run one at a time, end to end, so each exchange reads back its
    own record and the last one wins consistently."""

    @pytest.mark.parametrize("delays", [[0.1, 0.0], [0.0, 0.1]], ids=["first-slow", "second-slow"])
    async def test_each_call_returns_its_own_user(self, monkeypatch: pytest.MonkeyPatch, delays: list[float]) -> None:
        async with _embedded_auth():
            await EmbUser.signup(email="alice@x", password="p", bind=True)
            await EmbUser.signup(email="bob@x", password="p", bind=True)
            await SurrealDBConnectionManager.invalidate()
            _slow_info(monkeypatch, delays)

            alice, bob = await asyncio.gather(
                EmbUser.signin(email="alice@x", password="p", bind=True),
                EmbUser.signin(email="bob@x", password="p", bind=True),
            )

            assert alice.user.email == "alice@x"
            assert bob.user.email == "bob@x"
            # The last exchange wins, and the stored token is the session's: a replay keeps the identity.
            token = SurrealDBConnectionManager.get_session_token()
            assert token in (alice.tokens.access, bob.tokens.access)
            winner = alice if token == alice.tokens.access else bob
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == winner.user.email

    async def test_a_record_less_bind_cannot_pass_on_another_calls_record(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async with _embedded_auth() as client:
            await _define_locked(client)
            await EmbUser.signup(email="alice@x", password="p", bind=True)
            await SurrealDBConnectionManager.invalidate()
            _slow_info(monkeypatch, [0.1, 0.0])  # the locked exchange reads its record last

            locked, alice = await asyncio.gather(
                EmbLocked.signup(email="l@x", password="p", bind=True),
                EmbUser.signin(email="alice@x", password="p", bind=True),
                return_exceptions=True,
            )

            assert isinstance(locked, SurrealDbAuthenticationError)
            assert "no record" in str(locked)
            assert isinstance(alice, AuthResult)
            assert alice.user.email == "alice@x"
            assert SurrealDBConnectionManager.get_session_token() == alice.tokens.access
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "alice@x"

    @pytest.mark.parametrize("method", ["signin", "authenticate"])
    async def test_a_connection_level_call_waits_for_the_exchange(self, monkeypatch: pytest.MonkeyPatch, method: str) -> None:
        """The connection-level identity methods hold the same session: one landing while a ``bind=True`` exchange
        reads its record back waits for it, then wins — the exchange still returns its own user."""
        async with _embedded_auth():
            await EmbUser.signup(email="alice@x", password="p", bind=True)
            bob_token = (await EmbUser.signup(email="bob@x", password="p", bind=True)).tokens.access
            await SurrealDBConnectionManager.invalidate()
            in_info = _slow_info(monkeypatch, [0.1])  # alice's exchange reads its record back last

            async def as_bob() -> str:
                await in_info.wait()  # lands while alice's exchange waits in info()
                if method == "signin":
                    tokens = await SurrealDBConnectionManager.signin(
                        access="emb_user_access", variables={"email": "bob@x", "password": "p"}
                    )
                    return tokens.access
                await SurrealDBConnectionManager.authenticate(bob_token)
                return bob_token

            alice, bob_access = await asyncio.gather(EmbUser.signin(email="alice@x", password="p", bind=True), as_bob())

            assert alice.user.email == "alice@x"
            # Bob's call ran after the exchange, and the stored token is the session's: a replay keeps the identity.
            assert SurrealDBConnectionManager.get_session_token() == bob_access
            me = await SurrealDBConnectionManager.info()
            assert me is not None
            assert me["email"] == "bob@x"

    async def test_an_invalidate_waits_for_the_exchange(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``invalidate()`` landing while a ``bind=True`` exchange reads its record back waits for it: the exchange
        succeeds, then the session is the owner and nothing is stored."""
        async with _embedded_auth():
            await EmbUser.signup(email="alice@x", password="p", bind=True)
            await SurrealDBConnectionManager.invalidate()
            in_info = _slow_info(monkeypatch, [0.1])

            async def log_out() -> None:
                await in_info.wait()  # lands while alice's exchange waits in info()
                await SurrealDBConnectionManager.invalidate()

            alice, _ = await asyncio.gather(EmbUser.signin(email="alice@x", password="p", bind=True), log_out())

            assert alice.user.email == "alice@x"
            assert SurrealDBConnectionManager.get_session_token() is None
            assert await SurrealDBConnectionManager.info() is None  # the in-process owner, on the configured pair
            assert await EmbUser.objects().count() == 1

    @pytest.mark.parametrize("method", ["signin", "signup", "authenticate", "invalidate"])
    async def test_a_connection_level_call_follows_a_url_changed_while_waiting(
        self, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        """A connection-level identity call whose URL was re-pointed at a server while it waited for the engine
        serves that server, as :meth:`get_client` does: nothing runs on the embedded session."""
        real_guard = SurrealDBConnectionManager._embedded_guard

        @contextlib.asynccontextmanager
        async def switching_guard() -> AsyncIterator[None]:
            monkeypatch.setattr(SurrealDBConnectionManager, "_embedded_guard", real_guard)  # once
            SurrealDBConnectionManager.set_connection("ws://127.0.0.1:1/rpc", "root", "root", "ns", "db")
            async with real_guard():
                yield

        calls_by_method: dict[str, Callable[[], Coroutine[Any, Any, Any]]] = {
            "signin": lambda: SurrealDBConnectionManager.signin(access="account", variables=_ACCOUNT),
            "signup": lambda: SurrealDBConnectionManager.signup(access="account", variables=_ACCOUNT),
            "authenticate": lambda: SurrealDBConnectionManager.authenticate("a.b.c"),
            "invalidate": SurrealDBConnectionManager.invalidate,
        }
        async with embedded() as client:
            calls = _record_calls(monkeypatch, "signin", "signup", "authenticate", "invalidate", "use")
            urls = _count_constructions(monkeypatch, refuse_servers=True)
            monkeypatch.setattr(SurrealDBConnectionManager, "_embedded_guard", switching_guard)
            with pytest.raises((SurrealDbConnectionError, SurrealDbAuthenticationError)) as caught:
                await calls_by_method[method]()
            if method == "invalidate":
                # v0.51.0: invalidate() on a server opens a new client; its failure is the cause (spec §5.6).
                assert type(caught.value) is SurrealDbAuthenticationError
                assert isinstance(caught.value.__cause__, SurrealDbConnectionError)
                assert str(caught.value.__cause__) == "Can't connect to the database."
            else:
                assert type(caught.value) is SurrealDbConnectionError
                assert "Can't connect to the database" in str(caught.value)
            assert urls == ["ws://127.0.0.1:1/rpc"]
            assert _calls_of(calls, client) == []

    async def test_a_url_changed_while_waiting_for_the_engine_is_served_as_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A server URL configured meanwhile (another thread) is served as such: the exchange runs on its own
        server session, never on the embedded one."""
        real_guard = SurrealDBConnectionManager._embedded_guard

        @contextlib.asynccontextmanager
        async def switching_guard() -> AsyncIterator[None]:
            monkeypatch.setattr(SurrealDBConnectionManager, "_embedded_guard", real_guard)  # once
            SurrealDBConnectionManager.set_connection("ws://127.0.0.1:1/rpc", "root", "root", "ns", "db")
            async with real_guard():
                yield

        async with _embedded_auth() as client:
            calls = _record_calls(monkeypatch, "signin", "info")
            urls = _count_constructions(monkeypatch, refuse_servers=True)
            monkeypatch.setattr(SurrealDBConnectionManager, "_embedded_guard", switching_guard)
            with pytest.raises(SurrealDbConnectionError, match="Can't connect to the database"):
                await EmbUser.signin(email="b@x", password="p", bind=True)
            assert urls == ["ws://127.0.0.1:1/rpc"]
            assert _calls_of(calls, client) == []


# README section 26, the comparison tables and the ROADMAP parity notes (spec §11, AC-14; P1, P2, P3, P5)

_ROADMAP = Path(__file__).resolve().parents[1] / "docs" / "ROADMAP.md"
_SECTION_26 = "## 26. Embedded engine and test fixtures"
#: The last sentence of the ROADMAP's "Embedded URLs" note, whitespace normalised: planned, and once v0.40.0 is
#: released (the factories and the pytest plugin shipped).
_PLANNED_FIXTURES_NOTE_40 = (
    "Base test fixtures (`SurrealFixture`, `@fixture`, `embedded_database()`) ship in v0.25.0; "
    "factories (`ModelFactory`, `Faker`) in v0.40.0."
)
_RELEASED_FIXTURES_NOTE_40 = (
    "Base test fixtures (`SurrealFixture`, `@fixture`, `embedded_database()`) ship in v0.25.0; "
    "factories (`ModelFactory`, `Faker`) and the pytest plugin shipped in v0.40.0 (README section 41)."
)


def _released_40(roadmap: str) -> bool:
    """Whether *roadmap* records v0.40.0 (model factories) as released: its Phase H row carries the ✅ the release
    adds (the same rule as ``tests/test_type_relation.py``)."""
    rows = [cells for _, cells in _table_rows(_subsection("### 🛠️ Phase H — Tooling", roadmap))]
    return rows[2][0] == "✅ v0.40.0"


def _section_26() -> str:
    return _doc_part(_SECTION_26)


def _section_26_examples() -> list[str]:
    """Section 26's ``python`` blocks, in order."""
    blocks: list[str] = re.findall(r"^```python\n(.*?)^```$", _section_26(), re.MULTILINE | re.DOTALL)
    assert blocks, "README section 26 has no example"
    return blocks


class TestReadmeEmbeddedExamplesE2E:
    """AC-14: every example of README section 26 runs as written on ``mem://`` (no server); the pytest recipe,
    which imports ``pytest_asyncio``, is only compiled."""

    async def test_section_26_examples(self, capsys: pytest.CaptureFixture[str]) -> None:
        namespace: dict[str, Any] = {"__name__": "readme_section_26"}
        compiled_only = 0
        try:
            for code in _section_26_examples():
                compiled = compile(code, "<README section 26>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
                if "import pytest_asyncio" in code:
                    compiled_only += 1
                    continue
                # A doctest of this repository's own README (trusted text), top-level awaits included.
                outcome = eval(compiled, namespace)
                if inspect.iscoroutine(outcome):
                    await outcome
        finally:
            namespace.clear()  # no client of the examples outlives them (closed-client rule)
            await SurrealDBConnectionManager.unset_connection()
        assert compiled_only == 1

        # What the examples print: the SDK's refusal of rocksdb:// (E11) and the live-query refusal (E1).
        printed = capsys.readouterr().out
        assert "The installed surrealdb SDK cannot open 'rocksdb://" in printed
        assert "issues/233" in printed
        assert embedded_module.live_unsupported("mem://") in printed
        assert not SurrealDBConnectionManager.is_connected()


class TestReadmeEmbeddedWording:
    """Unit: what README section 26, the behaviour tables, the comparison tables and the ROADMAP parity notes say
    (spec §11, AC-14; P1, P2, P3, P5)."""

    def test_section_26_names(self) -> None:
        section = _normalised(_section_26())
        for name in (
            "is_embedded()",
            "embedded_database",
            "SurrealFixture",
            "2.3.10",
            "rocksdb://",
            "#233",
            "not yet supported by the official SDK",
            "del client",
        ):
            assert name in section, name

    def test_section_26_follows_section_25(self) -> None:
        """Section 26 is the embedded engine guide, ``docs/embedded.md``, its only section; in the manual it comes
        after section 25, and sections 27 (v0.26.0) to 41 (v0.40.0) all exist after the field types guide."""
        assert_guide_sections("embedded.md", [_SECTION_26])
        assert_manual_order("## 25. Geospatial fields", _SECTION_26)
        for section in (
            "## 27. Time travel (`as_of()`)",
            "## 28. Subqueries (`Subquery`)",
            "## 29. Query cache (`cache()`, `QueryCache`)",
            "## 30. Multiple databases (`add_connection()`, `using()`)",
            "## 31. Schema introspection (`DatabaseIntrospector`, `generate_models_from_db()`)",
            "## 32. Server-side events and stored functions (`Event`, `define_events()`, `define_function()`)",
            "## 33. Materialized views (`view_query`, `define_view()`)",
            "## 34. Relation constraints (`relation_in`, `define_relation()`)",
            "## 35. Model table DDL (`define_table()`, `schema_mode`, `permissions`)",
            "## 36. Full-text search (`search()`, `SearchScore`, `SearchHighlight`, `Analyzer`, `Index`)",
            "## 37. Vector search (`similar_to()`, `VectorField`, `Index(hnsw=True)`)",
            "## 38. Hybrid search (`hybrid_search()`, Reciprocal Rank Fusion)",
            "## 39. Migrations (`makemigrations()`, `MigrationExecutor`, operations)",
            "## 40. Command line (`surreal-orm-lite`)",
            "## 41. Test data factories (`ModelFactory`, `Faker`) and the pytest plugin",
        ):
            assert_manual_order("## 25. Geospatial fields", section)

    def test_subsections_in_order(self) -> None:
        headings = re.findall(r"^### (.*)$", _section_26(), re.MULTILINE)
        assert headings == [
            "In-process databases",
            "One engine per process",
            "What the embedded engine does not do",
            "Its SurrealQL is the 4.x line",
            "Identity on the embedded engine",
            "Test fixtures",
            "Coming from the full SurrealDB-ORM",
        ], headings

    def test_embedded_url_table(self) -> None:
        rows = _table_rows(_section_26(), "Embedded URL")
        firsts = [cells[0] for _, cells in rows]
        for scheme in ("mem://", "memory://", "surrealkv://", "surrealkv+versioned://", "file://", "rocksdb://"):
            assert any(scheme in first for first in firsts), scheme
        assert "`mem://`, `memory://`, `memory`" in firsts, "a bare memory is accepted by SDK 3.0 (v0.50.0)"
        [file_row] = [cells for _, cells in rows if "file://" in cells[0]]
        assert "SurrealKV" in file_row[1], file_row
        [rocksdb] = [cells for _, cells in rows if "rocksdb://" in cells[0]]
        assert "not yet supported by the official SDK" in rocksdb[1] and "#233" in rocksdb[1], rocksdb
        assert rocksdb[1].startswith("❌"), rocksdb
        assert all(cells[1].startswith("✅") for _, cells in rows if cells is not rocksdb), rows
        assert all(cells[2].startswith("❌") for _, cells in rows), "the full SurrealDB-ORM has no embedded engine"
        sentence = _normalised(_section_26())
        assert "A bare `memory` (no `://`) is accepted too (SDK 2.0.0 refused it)" in sentence
        assert "keeps no list of embedded schemes" in sentence

    def test_section_26_tables_have_no_raw_pipe_in_a_cell(self) -> None:
        tables = _tables(_section_26()) + _tables(_doc_part(_EMBEDDED_BEHAVIOUR))
        assert len(tables) == 2, tables
        for lines in tables:
            widths = {len(_cells(line)) for line in lines}
            assert len(widths) == 1 and "\\|" not in "".join(lines), lines

    def test_closed_client_rule_and_concurrency_advice(self) -> None:
        section = _section_26()
        engine = _normalised(_subsection("### One engine per process", section))
        assert "Since v0.50.0 (SDK 3.0) closing stops the engine" in engine and "`del client`" in engine
        assert "Never open one path from two processes" in engine
        fixtures = _normalised(_subsection("### Test fixtures", section))
        assert "`DEFINE TABLE`" in fixtures and "@retry_on_conflict()" in fixtures, fixtures

    def test_identity_subsection(self) -> None:
        identity = _normalised(_subsection("### Identity on the embedded engine", _section_26()))
        assert "in-process owner" in identity and "`invalidate()`" in identity and "bind=True" in identity
        assert "the record does not fit the model, the session stays signed in as that record" in identity

    def test_server_clients_after_an_embedded_close(self) -> None:
        """``is_connected()`` stays true on a loop that keeps a server client, and a lost identity stays lost."""
        engine = _normalised(_subsection("### One engine per process", _section_26()))
        assert "`is_connected()` stays `True` on an event loop that keeps one" in engine
        assert "does not end that state" in engine
        rows = [cells for _, cells in _table_rows(_doc_part(_EMBEDDED_BEHAVIOUR))]
        [closing] = [cells for cells in rows if cells[0].startswith("Closing")]
        assert "`close_connection()` and `reconnect()` leave the server clients open" in closing[1], closing

    def test_pytest_recipe(self) -> None:
        """P3: the fixture is ``surreal_db`` and yields nothing; the full ORM's ``users(surreal_db)`` follows."""
        [recipe] = [code for code in _section_26_examples() if "import pytest_asyncio" in code]
        assert "async def surreal_db():" in recipe and "async def users(surreal_db):" in recipe
        assert "async with embedded_database():\n        yield\n" in recipe
        assert "UserFixtures.load()" in recipe
        assert "#" not in recipe, "the recipe has no inline comment"

    def test_coming_from_the_full_orm(self) -> None:
        """P5 and spec §11: the bullets of a full SurrealDB-ORM user."""
        text = _normalised(_subsection("### Coming from the full SurrealDB-ORM", _section_26()))
        for word in ("resets", "id", "TypeError", "is_embedded()", "embedded_database()"):
            assert word in text, word
        assert "**`ModelFactory` and `Faker`**, and a pytest plugin with the `surreal_db` fixture, are in" in text, text
        assert "come in v0.40.0" not in text, text

    def test_embedded_behaviour_table(self) -> None:
        """Four cells a row, each "Since" a release; v0.25.0's rows first and together, in a table in version order
        that keeps its widths and its catch-all last row (later releases add their rows in version order)."""
        part = _doc_part(_EMBEDDED_BEHAVIOUR)
        [lines] = _tables(part)
        assert _cells(lines[0]) == [
            "ORM capability",
            "Embedded engine (SDK 3.0, SurrealDB 4.0 core)",
            "Servers (2.x, 3.x and 4.x)",
            "Since",
        ]
        rows = [cells for _, cells in _table_rows(part)]
        assert all(len(cells) == 4 for cells in rows), rows
        assert release(rows[0][3]) == (0, 25, 0), rows[0]
        assert_embedded_rows([cells for cells in rows[:-1] if release(cells[3]) == (0, 25, 0)])
        firsts = " ".join(cells[0] for cells in rows).lower()
        for row in (
            "live queries",
            "change feeds",
            "model auth",
            "`invalidate()`",
            "parse errors",
            "urls the sdk refuses",
            "namespace/database change",
            "concurrent first writes",
            "`ephemeral_client()`",
            "anonymous session",
            "transaction()",
            "time travel (`as_of()`)",
        ):
            assert row in firsts, row

    def test_behaviour_tables_point_to_each_other(self) -> None:
        header = _normalised(_doc_part("## ORM behaviour: SurrealDB 2.x, 3.x and 4.x").split("\n|", 1)[0])
        assert "(#orm-behaviour-the-embedded-engine)" in header, header
        assert "(embedded.md#26-embedded-engine-and-test-fixtures)" in _doc_part(_EMBEDDED_BEHAVIOUR)

    def test_connections_requirements_compatibility_features_and_roadmap(self) -> None:
        loops = _normalised(_doc_part("## Connections and event loops"))
        assert "An embedded URL is the exception" in loops and "one client for the whole process" in loops
        requirements = [cells for _, cells in _table_rows(_doc_part("## Requirements"))]
        assert any(cells[0] == "SurrealDB" and "the SDK's embedded engine" in cells[1] for cells in requirements)
        compatibility = [cells for _, cells in _table_rows(_doc_part("# Compatibility"))]
        assert [
            "Embedded engine (SDK 3.0.0: SurrealDB 4.0.0 core)",
            "3.0",
            "✅ Tested (in-process, `[embedded]`)",
        ] in compatibility
        features = [cells for _, cells in _table_rows(_doc_part("## Features"))]
        assert ["Embedded engine (mem://, surrealkv://) & test fixtures", "✅"] in features, features
        roadmap = [cells for _, cells in _table_rows(_doc_part("## Roadmap"))]
        assert ["v0.25.0", "Embedded test engine", "✅ Released"] in roadmap, roadmap

    def test_readme_comparison_table(self) -> None:
        """P1: the lite cell is the 2nd; the full SurrealDB-ORM has no embedded engine."""
        part = _doc_part("## SurrealDB-ORM-lite vs SurrealDB-ORM")
        [lines] = _tables(part)
        assert _cells(lines[0]) == ["Feature", "ORM-lite (official SDK)", "ORM (custom SDK)"]
        rows = [cells for _, cells in _table_rows(part)]
        [embedded] = [cells for cells in rows if cells[0] == "Embedded engine"]
        assert "v0.25.0" in embedded[1] and "❌" in embedded[2], embedded
        assert embedded == ["Embedded engine", "✅ v0.25.0 (mem://, surrealkv://; rocksdb:// #233)", "❌ (HTTP/WebSocket only)"]
        [fixtures] = [cells for cells in rows if cells[0] == "Test Fixtures & Factories"]
        assert "v0.25.0" in fixtures[1] and "v0.40.0" in fixtures[1], fixtures
        assert fixtures == ["Test Fixtures & Factories", "✅ v0.25.0 SurrealFixture; ✅ v0.40.0 factories", "✅"]
        assert [cells[0] for cells in rows].index("Embedded engine") == [cells[0] for cells in rows].index(
            "Geospatial Fields"
        ) + 1
        assert "; the official SDK's in-process engine (section 26) is lite-only." in _readme()

    def test_roadmap_parity_notes(self) -> None:
        """P2: the full SurrealDB-ORM has no embedded engine; fixtures ship in v0.25.0, factories in v0.40.0 (moved up
        one by the model table DDL of v0.34.0, issue #292). The planned form or the released one, as the Phase H row
        of v0.40.0 decides (``_released_40()``)."""
        roadmap = _ROADMAP.read_text(encoding="utf-8")
        released_40 = _released_40(roadmap)
        comparison = roadmap.split("\n## SurrealDB-ORM vs SurrealDB-ORM-lite Comparison\n", 1)[1].split("\n#", 1)[0]
        [lines] = _tables(comparison)
        assert _cells(lines[0]) == ["Feature", "ORM (full)", "ORM-lite"]
        [row] = [line for line in lines if line.startswith("| Embedded / versioned engine")]
        assert "| yes" not in row, row
        # The release marks the row ✅: it reads the same with or without the marker (v0.26.0).
        assert _cells(row) in (
            ["Embedded / versioned engine", "no", "v0.25 – v0.26"],
            ["Embedded / versioned engine", "no", "✅ v0.25 – v0.26"],
        ), row
        [fixtures] = [line for line in lines if line.startswith("| Test fixtures & factories")]
        fixtures_40 = "✅ v0.25.0 + ✅ v0.40.0" if released_40 else "v0.25.0 + v0.40.0"
        assert _cells(fixtures) == ["Test fixtures & factories", "yes", fixtures_40], fixtures
        for name in ("rocksdb://", "#233", "2.3.10", "surrealdb[embedded]"):
            assert name in roadmap, name
        assert "To confirm" not in roadmap, "footnotes ¹/² are resolved"
        assert "\n### Embedded URLs\n" in roadmap, "the parity note"
        raw_note = roadmap.split("\n### Embedded URLs\n", 1)[1].split("\n## ", 1)[0]
        note = _normalised(raw_note)
        assert "The full SurrealDB-ORM has no embedded engine (HTTP/WebSocket only)" in note
        assert "SurrealDB core 4.0.0 with SDK 3.0.0" in note and "SurrealDB core 2.3.10 with SDK 2.0.0" in note
        assert (_RELEASED_FIXTURES_NOTE_40 if released_40 else _PLANNED_FIXTURES_NOTE_40) in note, note
        rows = _table_rows(raw_note, "Embedded URL")
        firsts = [cells[0] for _, cells in rows]
        for scheme in ("mem://", "surrealkv://", "surrealkv+versioned://", "file://", "rocksdb://"):
            assert any(scheme in first for first in firsts), scheme
        assert all(cells[2].startswith("❌") for _, cells in rows), rows
