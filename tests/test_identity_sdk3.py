"""SDK 3.0 (v0.50.0): no request of the ORM's ever runs under an identity nobody chose — client part.

SDK 3.0's WebSocket client opens a new socket for any request made once its socket is gone, and that socket carries
none of the session the ORM set up (measured, M26). A client the ORM no longer
serves — dropped, closed by ``close_connection()``, of a connection's previous settings — is **retired**: it refuses
every request with a ``SurrealDbConnectionError`` and opens no socket: retryable after a drop (the ORM carries on with a
new client), not retryable after a deliberate retirement (``close_connection()``, new settings, a closed loop). That holds for every holder of
the client: a ``get_client()`` result the application kept, an interactive transaction begun before the drop, a live
stream started on it.

v0.50.0 turned the SDK's token renewal off on the ORM's clients: the SDK would have spent the refresh token the ORM
stored (they are single use). v0.51.0 signs the configured user in through the SDK (``auth=``) and lets it renew that
identity; no shared client holds a refresh token any more (the sign-in exchange), which the pins of the SDK's token
handling below hold.

E2E tests run through :class:`tests._proxy.CuttableProxy`, whose connection count shows whether a client opened a
socket. Nothing here is version-gated except the 3.x/4.x features (interactive transactions, refresh tokens), which
skip on 2.x by capability.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import contextlib
import inspect
import json
import os
import textwrap
import time
from typing import Any

import pytest

from surreal_orm_lite import SurrealDBConnectionManager, _client
from surreal_orm_lite._sdk import AsyncSurreal, Features, SdkAsyncHttpConnection, SdkAsyncWsConnection
from surreal_orm_lite.exceptions import SurrealDbAuthenticationError, SurrealDbConnectionError
from surreal_orm_lite.live import is_connection_failure, is_dead
from tests._proxy import CuttableProxy, _RequestLog
from tests.test_auth import AUTH_TABLE, PASSWORD, REFRESH_ACCESS, _unique_email, auth_client
from tests.test_reconnect import (
    OWNED_ACCESS,
    TABLE,
    Reconnected,
    _direct_lives,
    _direct_query,
    _next_within,
    _plain_id,
    _resubscribed,
    _wait_dead,
    fast_backoff,  # noqa: F401 - the fixture, used by name below
    proxied,
    record_user,
)

# ==================== The SDK layout retire() relies on (C7) ====================


def _ws_methods() -> dict[str, set[str]]:
    """For each method of ``AsyncWsSurrealConnection``, the names of the ``self.<name>(…)`` calls it makes."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(SdkAsyncWsConnection)))
    klass = next(node for node in tree.body if isinstance(node, ast.ClassDef))
    methods: dict[str, set[str]] = {}
    for node in klass.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            calls = methods.setdefault(node.name, set())
            for inner in ast.walk(node):
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and isinstance(inner.func.value, ast.Name)
                    and inner.func.value.id == "self"
                ):
                    calls.add(inner.func.attr)
    return methods


def _reached_from(start: str, methods: dict[str, set[str]]) -> set[str]:
    """The transitive closure of the ``self.<m>()`` calls made from *start*."""
    reached: set[str] = set()
    todo = [start]
    while todo:
        for name in methods.get(todo.pop(), set()):
            if name not in reached:
                reached.add(name)
                todo.append(name)
    return reached


class TestSdkLayout:
    """What ``_client.retire()`` relies on in the SDK's WebSocket client: every request path goes through
    ``connect()``, and ``close()`` never does."""

    def test_the_request_paths_call_connect(self) -> None:
        for method in ("_send", "refresh"):
            assert "connect" in getattr(SdkAsyncWsConnection, method).__code__.co_names, method
        methods = _ws_methods()
        for method in ("kill", "query_raw", "begin", "commit", "cancel", "signin", "use", "authenticate"):
            assert "connect" in _reached_from(method, methods), method

    def test_only_connect_opens_a_socket(self) -> None:
        methods = _ws_methods()
        openers = {name for name, calls in methods.items() if "_open_socket" in calls}
        assert openers == {"_connect_locked", "_reopen"}

    def test_close_never_reaches_connect(self) -> None:
        reached = _reached_from("close", _ws_methods())
        assert not reached & {"connect", "_connect_locked", "_open_socket", "_reopen"}, (
            "SDK close() now reconnects: retire() must close before installing the connect override"
        )


#: What a pin of the SDK's token handling says when it fails (v0.51.0).
_TOKEN_HANDLING_CHANGED = "SDK 3.x changed the reconnect or token handling: re-measure before upgrading"


def _expiring_jwt(seconds: float = 3600.0) -> str:
    """An unsigned JWT whose ``exp`` is *seconds* from now: what the SDK reads to time a renewal."""

    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    now = int(time.time())
    return f"{part({'alg': 'HS512', 'typ': 'JWT'})}.{part({'iat': now, 'exp': now + int(seconds)})}.signature"


def _ws_client(*, renew_access: bool) -> Any:
    """A real SDK WebSocket client, never connected, on a port nothing listens on."""
    return AsyncSurreal("ws://127.0.0.1:9/rpc", reconnect=False, streaming=False, renew_access=renew_access, timeout=None)


class TestSdkTokenLayout:
    """What the sign-in exchange (v0.51.0) relies on in the SDK: a token given to a client on its own leaves it no
    refresh token, and a client with none on a session the caller chose arms no renewal."""

    def test_a_websocket_token_given_alone_drops_the_refresh_token_of_another(self) -> None:
        client = _ws_client(renew_access=False)
        root = client._registry.root
        root.access, root.refresh = "earlier-access", "earlier-refresh"

        client._note_authenticated(None, "new-access")

        assert (root.access, root.refresh) == ("new-access", None), _TOKEN_HANDLING_CHANGED

    async def test_an_http_token_given_alone_drops_the_refresh_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = AsyncSurreal("http://127.0.0.1:9", reconnect=False, streaming=False, renew_access=False, timeout=1.0)
        sent: list[Any] = []

        async def _send(message: Any, operation: str, **kwargs: Any) -> dict[str, Any]:
            sent.append(message)
            return {"result": None}

        monkeypatch.setattr(client, "_send", _send)
        client.token, client._refresh_token = "earlier-access", "earlier-refresh"

        await client.authenticate("new-access")

        assert len(sent) == 1, _TOKEN_HANDLING_CHANGED
        assert (client.token, client._refresh_token) == ("new-access", None), _TOKEN_HANDLING_CHANGED

    async def test_no_renewal_is_armed_without_a_refresh_token_on_a_chosen_session(self) -> None:
        client = _ws_client(renew_access=True)
        root = client._registry.root
        root.access, root.refresh, root.auth_chosen = _expiring_jwt(), None, True

        client._root_auth_changed()

        assert client._renewal is None, _TOKEN_HANDLING_CHANGED

    async def test_a_renewal_is_armed_with_a_refresh_token(self) -> None:
        """The control of the pin above: the same session holding a refresh token arms one."""
        client = _ws_client(renew_access=True)
        root = client._registry.root
        root.access, root.refresh, root.auth_chosen = _expiring_jwt(), "a-refresh-token", True
        try:
            client._root_auth_changed()

            assert client._renewal is not None, _TOKEN_HANDLING_CHANGED
        finally:
            client._cancel_renewal()


def _self_call_lines(klass: type, method: str) -> dict[str, list[int]]:
    """The source lines of each ``self.<name>(…)`` call in *klass*'s *method*, by name."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(getattr(klass, method))))
    lines: dict[str, list[int]] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "self"
        ):
            lines.setdefault(node.func.attr, []).append(node.lineno)
    return lines


class TestSdkProviderLayout:
    """What the configured identity's sign-in through ``auth=`` (v0.51.0) relies on in the SDK: a token the ORM gives
    a client becomes the client's chosen identity only once the server accepted it, and an HTTP client's first
    request (the ORM's ``use()``) is the one that signs it in."""

    @pytest.mark.parametrize("klass", [SdkAsyncWsConnection, SdkAsyncHttpConnection], ids=["ws", "http"])
    def test_authenticate_notes_the_chosen_identity_after_the_server_answered(self, klass: type) -> None:
        lines = _self_call_lines(klass, "authenticate")
        assert lines.get("_send") and lines.get("_note_chosen_auth"), _TOKEN_HANDLING_CHANGED
        assert max(lines["_send"]) < min(lines["_note_chosen_auth"]), _TOKEN_HANDLING_CHANGED

    def test_an_http_use_is_sent_like_any_request(self) -> None:
        assert "_send" in SdkAsyncHttpConnection.use.__code__.co_names, _TOKEN_HANDLING_CHANGED
        assert "_authorise" in SdkAsyncHttpConnection._send.__code__.co_names, _TOKEN_HANDLING_CHANGED


def _direct_calls(function: Any) -> list[ast.Call]:
    """The calls *function*'s own body makes, nested function definitions left out."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    calls: list[ast.Call] = []
    todo: list[ast.AST] = list(ast.iter_child_nodes(tree.body[0]))
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Call):
            calls.append(node)
        todo.extend(ast.iter_child_nodes(node))
    return calls


def _status_calls(function: Any) -> set[str]:
    """The statuses *function* sets itself (``self._set_status("<status>", …)``)."""
    return {
        call.args[0].value
        for call in _direct_calls(function)
        if isinstance(call.func, ast.Attribute)
        and call.func.attr == "_set_status"
        and call.args
        and isinstance(call.args[0], ast.Constant)
    }


#: The functions of the SDK's session tracking that may write a session's access token.
_TOKEN_WRITERS = {"_note_tokens", "_note_authenticated", "_note_signed_out", "_note_reset", "token"}


class TestSdkReconnectLayout:
    """What the guard of a shared WebSocket client (v0.51.0) relies on in the SDK's reconnect: every request goes
    through ``connect()``, which waits for a reconnect in progress; the reader announces a drop before it stops; the
    replay never goes through ``connect()``; and every change of a session's token is announced."""

    def test_every_request_path_calls_connect(self) -> None:
        for method in ("_send", "refresh", "revoke", "begin", "_renew"):
            assert "connect" in getattr(SdkAsyncWsConnection, method).__code__.co_names, (method, _TOKEN_HANDLING_CHANGED)
        assert "connect" in _reached_from("kill", _ws_methods()), _TOKEN_HANDLING_CHANGED
        for method in ("commit", "cancel"):
            assert "_send" in getattr(SdkAsyncWsConnection, method).__code__.co_names, (method, _TOKEN_HANDLING_CHANGED)
        assert "_await_reconnect" in SdkAsyncWsConnection.connect.__code__.co_names, _TOKEN_HANDLING_CHANGED

    def test_the_replay_never_goes_through_connect(self) -> None:
        methods = _ws_methods()
        for method in ("_restore", "_restore_session"):
            reached = _reached_from(method, methods) | methods[method]
            assert "_note_signed_out" in reached, (method, _TOKEN_HANDLING_CHANGED)
            assert not reached & {"connect", "_send"}, (method, _TOKEN_HANDLING_CHANGED)
        assert {name for name, calls in methods.items() if "_restore" in calls} == {"_reopen"}, _TOKEN_HANDLING_CHANGED

    def test_the_reader_announces_a_drop_before_it_stops(self) -> None:
        module = inspect.getmodule(SdkAsyncWsConnection)
        tree = ast.parse(textwrap.dedent(inspect.getsource(module._read_frames)))  # type: ignore[union-attr]
        finally_calls = [
            node.func.attr
            for statement in ast.walk(tree)
            if isinstance(statement, ast.Try)
            for block in statement.finalbody
            for node in ast.walk(block)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        ]
        assert "_reader_stopped" in finally_calls, _TOKEN_HANDLING_CHANGED
        assert {"reconnecting", "disconnected"} <= _status_calls(SdkAsyncWsConnection._reader_stopped), _TOKEN_HANDLING_CHANGED

    def test_a_session_token_is_written_only_where_it_is_announced(self) -> None:
        for module in (inspect.getmodule(SdkAsyncWsConnection._note_tokens), inspect.getmodule(SdkAsyncWsConnection)):
            tree = ast.parse(inspect.getsource(module))  # type: ignore[arg-type]
            for function in ast.walk(tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(function):
                    for target in node.targets if isinstance(node, ast.Assign) else []:
                        if isinstance(target, ast.Attribute) and target.attr == "access":
                            assert function.name in _TOKEN_WRITERS, (function.name, _TOKEN_HANDLING_CHANGED)
        for name in ("_note_tokens", "_note_authenticated", "_note_signed_out", "_note_reset"):
            emits = [
                call
                for call in _direct_calls(getattr(SdkAsyncWsConnection, name))
                if isinstance(call.func, ast.Attribute)
                and call.func.attr == "_emit"
                and call.args
                and isinstance(call.args[0], ast.Constant)
                and call.args[0].value == "auth"
            ]
            assert emits, (name, _TOKEN_HANDLING_CHANGED)
            assert all(isinstance(call.args[-1], ast.Name) and call.args[-1].id == "session_id" for call in emits), (
                name,
                _TOKEN_HANDLING_CHANGED,
            )


# ==================== retire() ====================


def _unconnected_ws_client() -> Any:
    """A real SDK WebSocket client, never connected, on a port nothing listens on."""
    return AsyncSurreal("ws://127.0.0.1:9/rpc", reconnect=False, streaming=False, renew_access=False, timeout=None)


class TestRetireUnit:
    @pytest.mark.asyncio
    async def test_a_retired_client_refuses_every_request_and_never_connects(self) -> None:
        client = _unconnected_ws_client()

        await _client.retire(client, "retired by the test")

        for request in (client.query("RETURN 1"), client.query_raw("RETURN 1"), client.connect(), client.version()):
            with pytest.raises(SurrealDbConnectionError, match="retired by the test") as caught:
                await request
            assert caught.value.retryable is False  # type: ignore[attr-defined]
        assert client.socket is None
        assert _client.is_retired(client)
        assert is_dead(client)

    @pytest.mark.asyncio
    async def test_the_retirement_s_own_close_raises_nothing(self) -> None:
        client = _unconnected_ws_client()
        outcomes: list[BaseException | None] = []
        close = client.close

        async def _recording_close() -> None:
            try:
                await close()
            except BaseException as exc:
                outcomes.append(exc)
                raise
            outcomes.append(None)

        client.close = _recording_close

        await _client.retire(client, "retired")

        assert outcomes == [None]

    @pytest.mark.asyncio
    async def test_the_first_reason_stays(self) -> None:
        client = _unconnected_ws_client()
        _client.refuse(client, "first")
        await _client.retire(client, "second")

        with pytest.raises(SurrealDbConnectionError, match="first"):
            await client.query("RETURN 1")

    @pytest.mark.asyncio
    async def test_a_drop_refusal_is_retryable(self) -> None:
        """D19 as amended (2026-11-06): a refusal caused by a drop is retryable, as in v0.40.3."""
        client = _unconnected_ws_client()
        _client.refuse(client, "dropped", retryable=True)

        with pytest.raises(SurrealDbConnectionError, match="dropped") as caught:
            await client.query("RETURN 1")
        assert caught.value.retryable is True  # type: ignore[attr-defined]
        assert is_connection_failure(caught.value, None)

    @pytest.mark.asyncio
    async def test_a_deliberate_retirement_replaces_a_drop_refusal(self) -> None:
        """A client already refused by a drop, then retired on purpose (close_connection(), loop teardown), ends
        with the deliberate, non-retryable refusal."""
        client = _unconnected_ws_client()
        _client.refuse(client, "dropped", retryable=True)
        await _client.retire(client, "closed on purpose")

        with pytest.raises(SurrealDbConnectionError, match="closed on purpose") as caught:
            await client.query("RETURN 1")
        assert caught.value.retryable is False  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_a_drop_never_replaces_a_deliberate_retirement(self) -> None:
        client = _unconnected_ws_client()
        await _client.retire(client, "closed on purpose")
        _client.refuse(client, "dropped", retryable=True)

        with pytest.raises(SurrealDbConnectionError, match="closed on purpose") as caught:
            await client.query("RETURN 1")
        assert caught.value.retryable is False  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_refuse_on_drop_installs_a_retryable_refusal(self) -> None:
        """The reader's end (a drop) installs the retryable drop refusal; close_connection() afterwards replaces it."""
        client = _unconnected_ws_client()
        reader: asyncio.Task[None] = asyncio.get_running_loop().create_task(asyncio.sleep(0))
        client.recv_task = reader
        _client.refuse_on_drop(client, "dropped")
        await reader
        await asyncio.sleep(0)

        with pytest.raises(SurrealDbConnectionError, match="dropped") as caught:
            await client.query("RETURN 1")
        assert caught.value.retryable is True  # type: ignore[attr-defined]

        await _client.retire(client, "closed on purpose")
        with pytest.raises(SurrealDbConnectionError, match="closed on purpose") as caught:
            await client.query("RETURN 1")
        assert caught.value.retryable is False  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_an_http_client_is_closed_but_not_refused(self) -> None:
        """M33: an HTTP client holds no socket and sends the token it has; nothing to refuse."""
        client = AsyncSurreal("http://127.0.0.1:9", reconnect=False, streaming=False, renew_access=False, timeout=30.0)

        await _client.retire(client, "retired")

        assert not _client.is_retired(client)


# ==================== Retired clients, end to end (AC-18) ====================


class TestRetiredClientsE2E:
    @pytest.mark.asyncio
    async def test_a_kept_client_refuses_its_next_request_after_a_drop(self) -> None:
        async with proxied() as proxy:
            kept = await SurrealDBConnectionManager.get_client()
            proxy.cut()
            await _wait_dead(kept)
            opened = proxy.connections

            with pytest.raises(SurrealDbConnectionError) as caught:
                await kept.query("RETURN 1")

            # A drop is retryable (v0.40.3 contract, D19 as amended): the retry runs on a new client of the ORM's.
            assert caught.value.retryable is True  # type: ignore[attr-defined]
            assert is_connection_failure(caught.value, None)
            assert proxy.connections == opened
            # The ORM itself carries on, on a new connection of its own.
            assert await Reconnected.objects().all() == []
            assert proxy.connections == opened + 1
            with pytest.raises(SurrealDbConnectionError):
                await kept.query("RETURN 1")
            assert proxy.connections == opened + 1

    @pytest.mark.asyncio
    async def test_a_kept_client_refuses_after_close_connection(self) -> None:
        async with proxied() as proxy:
            kept = await SurrealDBConnectionManager.get_client()
            await SurrealDBConnectionManager.close_connection()
            opened = proxy.connections

            with pytest.raises(SurrealDbConnectionError, match=r"close_connection\(\)") as caught:
                await kept.query("RETURN 1")

            assert caught.value.retryable is False  # type: ignore[attr-defined]
            assert proxy.connections == opened

    @pytest.mark.asyncio
    async def test_a_kept_client_of_a_removed_connection_refuses(self) -> None:
        async with CuttableProxy() as proxy:
            SurrealDBConnectionManager.add_connection(
                "retired_named",
                url=proxy.url(),
                user="root",
                password="root",
                namespace="ns",
                database="db",
                reconnect=False,
                renew_access=False,
            )
            kept = await SurrealDBConnectionManager.get_client("retired_named")
            await SurrealDBConnectionManager.remove_connection("retired_named")
            # The close runs in the background on this loop.
            await asyncio.sleep(0.05)
            opened = proxy.connections

            with pytest.raises(SurrealDbConnectionError, match="retired_named") as caught:
                await kept.query("RETURN 1")

            assert caught.value.retryable is False  # type: ignore[attr-defined]
            assert proxy.connections == opened

    @pytest.mark.asyncio
    async def test_an_interactive_transaction_begun_before_a_drop_refuses(self) -> None:
        async with proxied() as proxy:
            client = await SurrealDBConnectionManager.get_client()
            if not client.is_feature_supported(Features.TRANSACTIONS):
                pytest.skip("interactive transactions need SurrealDB 3.x or later")
            opened = 0
            with pytest.raises(SurrealDbConnectionError) as caught:
                async with SurrealDBConnectionManager.transaction() as tx:
                    assert tx.is_interactive
                    await Reconnected(id="before", name="a").save(tx=tx)
                    proxy.cut()
                    await _wait_dead(client)
                    opened = proxy.connections
                    await Reconnected(id="after", name="b").save(tx=tx)

            assert caught.value.retryable is True  # type: ignore[attr-defined]
            assert proxy.connections == opened
            assert await Reconnected.objects().all() == []

    @pytest.mark.asyncio
    async def test_a_kept_live_stream_opens_no_socket_after_a_drop(self) -> None:
        async with proxied() as proxy:
            stream = Reconnected.objects().live(auto_resubscribe=False)
            await stream.start()
            client = await SurrealDBConnectionManager.get_client()
            proxy.cut()
            await _wait_dead(client)
            opened = proxy.connections

            await stream.stop()

            assert proxy.connections == opened
            assert not stream.is_active

    @pytest.mark.asyncio
    async def test_a_kept_live_stream_opens_no_socket_after_close_connection(self) -> None:
        async with proxied() as proxy:
            stream = Reconnected.objects().live(auto_resubscribe=False)
            await stream.start()
            await SurrealDBConnectionManager.close_connection()
            opened = proxy.connections

            await stream.stop()

            assert proxy.connections == opened
            assert not stream.is_active


# ==================== Resubscription identity (AC-17) ====================

#: Requests that read or write no data: the handshake, and the identity calls themselves. A connection the ORM opens
#: signs in as the configured user, then replays the stored session token (v0.21.0) — before any other request.
_NO_DATA = frozenset({"version", "ping", "use", "signin", "authenticate"})


def _token_id(token: str) -> str:
    """The ``ID`` claim (the record user) of a SurrealDB access token."""
    payload = token.split(".")[1]
    return str(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["ID"])


def _identity_before_data(connection: _RequestLog) -> list[tuple[str, Any]]:
    """The identity calls *connection* sent before its first request that reads or writes data."""
    calls: list[tuple[str, Any]] = []
    for method, params in connection.requests:
        if method not in _NO_DATA:
            break
        if method in {"signin", "authenticate"}:
            calls.append((method, params))
    return calls


def _sent_live(connections: list[_RequestLog]) -> bool:
    return any(
        method == "query" and "LIVE SELECT" in str(params[0]).upper()
        for connection in connections
        for method, params in connection.requests
    )


@pytest.mark.usefixtures("fast_backoff")
class TestResubscriptionIdentityE2E:
    """After a drop, the ORM opens connections for a live stream only under the identity the stream ran as: the stored
    record user's token, sent before anything else; and none at all for an identity it may not replay. Read off the
    proxy's request log, connection by connection."""

    @pytest.mark.asyncio
    async def test_a_stored_record_identity_reconnects_as_itself_before_anything_else(self) -> None:
        async with proxied() as proxy, record_user(store=True) as user_id, Reconnected.objects().watch() as stream:
            old = stream.live_id
            before = proxy.connections
            proxy.cut()
            await _resubscribed(stream, old)
            await _direct_query(f"CREATE {TABLE}:mine SET owner = <record> '{user_id}';")
            envelope = await _next_within(stream)

            assert isinstance(envelope, dict)
            assert str(envelope["record"].id) == "mine"
            opened = proxy.log[before:]
            assert opened and _sent_live(opened)
            for connection in opened:
                # The last identity set before any data request is the record user's token, and nothing replaces it.
                method, params = _identity_before_data(connection)[-1]
                assert method == "authenticate", connection.requests
                assert _plain_id(_token_id(params[0])) == _plain_id(user_id)
                assert len(_identity_before_data(connection)) == sum(
                    method in {"signin", "authenticate"} for method in connection.methods()
                ), connection.requests

    @pytest.mark.asyncio
    async def test_a_stored_record_identity_signed_in_again_keeps_its_stream(self) -> None:
        """The same user signing in again gets a new token, not a new identity: the stream resubscribes after a
        drop."""
        async with proxied() as proxy, record_user(store=True) as user_id, Reconnected.objects().watch() as stream:
            client = await SurrealDBConnectionManager.get_client()
            email = await _client.query(client, "RETURN $auth.email;", {})
            before = SurrealDBConnectionManager.get_session_token()
            await SurrealDBConnectionManager.signin(access=OWNED_ACCESS, variables={"email": email})
            assert SurrealDBConnectionManager.get_session_token() != before
            old = stream.live_id
            proxy.cut()
            await _resubscribed(stream, old)
            await _direct_query(f"CREATE {TABLE}:again SET owner = <record> '{user_id}';")
            envelope = await _next_within(stream)

            assert isinstance(envelope, dict)
            assert str(envelope["record"].id) == "again"

    @pytest.mark.asyncio
    async def test_an_unstored_record_identity_opens_no_connection_and_leaves_no_live_query(self) -> None:
        async with proxied() as proxy, record_user(store=False):
            async with Reconnected.objects().watch() as stream:
                before = proxy.connections
                proxy.cut()
                with pytest.raises(SurrealDbAuthenticationError):
                    await _next_within(stream)
            await asyncio.sleep(0.2)

            assert proxy.connections == before
            assert await _direct_lives() == {}

    @pytest.mark.asyncio
    async def test_a_stream_of_another_database_opens_no_connection_and_leaves_no_live_query(self) -> None:
        async with proxied() as proxy:
            async with Reconnected.objects().watch() as stream:
                SurrealDBConnectionManager.set_connection(
                    url=proxy.url(),
                    user="root",
                    password="root",
                    namespace="ns",
                    database="elsewhere",
                    reconnect=False,
                    renew_access=False,
                )
                before = proxy.connections
                proxy.cut()
                with pytest.raises(SurrealDbAuthenticationError):
                    await _next_within(stream)
            await asyncio.sleep(0.2)

            assert proxy.connections == before
            assert await _direct_lives() == {}

    @pytest.mark.asyncio
    async def test_a_stream_yields_only_notifications_across_a_resubscribe(self) -> None:
        async with proxied() as proxy, Reconnected.objects().watch() as stream:
            old = stream.live_id
            await Reconnected(id="before", name="a").save()
            seen = [await _next_within(stream)]
            proxy.cut()
            await _resubscribed(stream, old)
            await Reconnected(id="after", name="b").save()
            seen.append(await _next_within(stream))

            assert all(isinstance(envelope, dict) for envelope in seen), seen
            assert [envelope["action"] for envelope in seen] == ["CREATE", "CREATE"]
            assert [str(envelope["record"].id) for envelope in seen] == ["before", "after"]


def _http_url() -> str:
    return f"http://{os.environ.get('SURREALDB_HOST', 'localhost')}:{os.environ.get('SURREALDB_PORT', '8000')}"


class TestHttpClientAfterTeardownE2E:
    @pytest.mark.asyncio
    async def test_a_kept_http_client_keeps_its_own_identity(self) -> None:
        """M33 (SDK 3.0.0): ``close()`` of an HTTP client closes its pooled session only; the client keeps its token,
        namespace and database. A reference kept after ``close_connection()`` sends as the identity it had — never as
        another one — so the ORM does not retire HTTP clients, as with SDK 2.0."""
        SurrealDBConnectionManager.set_connection(url=_http_url(), user="root", password="root", namespace="ns", database="db")
        kept = await SurrealDBConnectionManager.get_client()
        before = await _client.query(kept, "RETURN [$session.ns, $session.db, $token.ID]")

        await SurrealDBConnectionManager.close_connection()

        assert not _client.is_retired(kept)
        assert await _client.query(kept, "RETURN [$session.ns, $session.db, $token.ID]") == before
        # Still the configured root user: a root-only statement is accepted.
        assert isinstance(await _client.query(kept, "INFO FOR DB"), dict)


# ==================== Token renewal is off (AC-19) ====================

#: A refreshable access method whose access token lives 3 seconds: SDK 3.0 would renew it ≈ 2.7 s after signin.
_SHORT_REFRESH_ACCESS = f"""
DEFINE ACCESS OVERWRITE {REFRESH_ACCESS} ON DATABASE TYPE RECORD
  SIGNUP ( CREATE {AUTH_TABLE} SET email = $email, pass = crypto::argon2::generate($pass) )
  SIGNIN ( SELECT * FROM {AUTH_TABLE} WHERE email = $email AND crypto::argon2::compare(pass, $pass) )
  WITH REFRESH DURATION FOR TOKEN 3s, FOR SESSION 12h, FOR GRANT 30d;
"""


class TestRefreshTokenRenewalE2E:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("scheme", ["ws", "http"])
    async def test_a_stored_refresh_token_is_still_valid_past_the_renewal_point(self, scheme: str) -> None:
        """With ``renew_access=False`` (the v0.50.x behaviour), nothing renews the stored pair behind the caller's
        back: the refresh token stored at sign-in is still the one to exchange."""
        async with auth_client(scheme=scheme, renew_access=False) as client:
            if not client.is_feature_supported(Features.REFRESH_TOKENS):
                pytest.skip("refresh tokens need SurrealDB 3.x or later")
            await _client.query(client, _SHORT_REFRESH_ACCESS)
            email = _unique_email()
            await SurrealDBConnectionManager.signup(access=REFRESH_ACCESS, variables={"email": email, "pass": PASSWORD})
            tokens = await SurrealDBConnectionManager.signin(
                access=REFRESH_ACCESS, variables={"email": email, "pass": PASSWORD}
            )
            stored = SurrealDBConnectionManager.get_refresh_token()
            assert stored is not None and stored == tokens.refresh

            await asyncio.sleep(3.5)
            # The HTTP client renews before a request, when its token is due: make one (its token has expired, so it
            # may be refused — what matters is what happened to the refresh token).
            with contextlib.suppress(Exception):
                await _client.query(client, "RETURN 1")

            renewed = await SurrealDBConnectionManager.signin(access=REFRESH_ACCESS, refresh=stored)

            assert renewed.access
            assert renewed.refresh and renewed.refresh != stored
