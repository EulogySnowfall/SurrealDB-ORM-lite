"""Tests for v0.19.0 — live queries (base): ``live()``, ``subscribe_live()``, ``kill()``.

Live queries work on **both** supported SurrealDB lines, so almost nothing here is
version-gated. The two measured divergences each get both branches, probed at runtime:

* a live query on a table that does not exist raises on 3.x and succeeds on 2.6.x;
* after ``kill()``, 3.x sends a ``KILLED`` notification and 2.6.x sends nothing — the ORM
  makes both terminate the stream, and the tests assert termination, not the mechanism.

Every test that consumes a stream does so inside ``asyncio.wait_for``: a live query that never
terminates would otherwise hang the whole suite instead of failing one test.
"""

import asyncio
from enum import StrEnum
from typing import Any
from uuid import UUID

import pytest

from surreal_orm_lite import BaseSurrealModel, SurrealDBConnectionManager, _client
from surreal_orm_lite.enum import LiveAction
from surreal_orm_lite.exceptions import SurrealDbConnectionError, SurrealDbError, SurrealDbNotFoundError
from tests.conftest import orm_client


class _FakeClient:
    """Stand-in for the SDK connection: only ``live_queues`` matters to the registry."""

    def __init__(self) -> None:
        self.live_queues: dict[str, list[Any]] = {}


def _fed(client: Any, key: str) -> list[Any]:
    """The ORM queues *client*'s ``live_queues`` feeds for *key*: each entry is a feed wrapping one (v0.50.0)."""
    return [feed.queue for feed in client.live_queues.get(key, [])]


class Watched(BaseSurrealModel):
    id: str
    name: str = ""


# ==================== Task 1 — LiveAction ====================


class TestLiveAction:
    def test_is_a_str_enum(self) -> None:
        assert issubclass(LiveAction, StrEnum)

    def test_members_equal_the_raw_server_strings(self) -> None:
        assert LiveAction.CREATE == "CREATE"
        assert LiveAction.UPDATE == "UPDATE"
        assert LiveAction.DELETE == "DELETE"

    def test_carries_the_3x_killed_action(self) -> None:
        assert LiveAction.KILLED == "KILLED"


# ==================== Task 1 — subscriber registry ====================


class TestSubscriberRegistry:
    """The registry is keyed by event loop, so every test here runs inside one."""

    @pytest.mark.asyncio
    async def test_register_returns_a_queue_visible_to_both_registries(self) -> None:
        from surreal_orm_lite import live

        client = _FakeClient()
        queue = live.register_subscriber(client, "abc")
        assert queue in _fed(client, "abc")
        assert queue in live._bucket()["abc"]
        live.close_subscribers("abc")

    @pytest.mark.asyncio
    async def test_close_pushes_the_sentinel_to_every_queue(self) -> None:
        from surreal_orm_lite import live

        client = _FakeClient()
        first = live.register_subscriber(client, "abc")
        second = live.register_subscriber(client, "abc")
        live.close_subscribers("abc")
        assert first.get_nowait() is live._STREAM_END
        assert second.get_nowait() is live._STREAM_END

    @pytest.mark.asyncio
    async def test_close_drops_the_entry_and_is_idempotent(self) -> None:
        from surreal_orm_lite import live

        client = _FakeClient()
        live.register_subscriber(client, "abc")
        live.close_subscribers("abc")
        assert "abc" not in live._bucket()
        live.close_subscribers("abc")  # must not raise

    @pytest.mark.asyncio
    async def test_unregister_leaves_the_other_subscribers_intact(self) -> None:
        from surreal_orm_lite import live

        client = _FakeClient()
        first = live.register_subscriber(client, "abc")
        second = live.register_subscriber(client, "abc")
        live.unregister_subscriber(client, "abc", first)
        assert live._bucket()["abc"] == [second]
        assert _fed(client, "abc") == [second]
        live.close_subscribers("abc")

    @pytest.mark.asyncio
    async def test_unregister_of_the_last_queue_drops_the_entry(self) -> None:
        from surreal_orm_lite import live

        client = _FakeClient()
        only = live.register_subscriber(client, "abc")
        live.unregister_subscriber(client, "abc", only)
        assert "abc" not in live._bucket()

    @pytest.mark.asyncio
    async def test_accepts_a_uuid_as_well_as_a_string(self) -> None:
        from uuid import uuid4

        from surreal_orm_lite import live

        client = _FakeClient()
        key = uuid4()
        queue = live.register_subscriber(client, key)
        assert queue in _fed(client, str(key))
        live.close_subscribers(key)
        assert str(key) not in live._bucket()

    @pytest.mark.asyncio
    async def test_close_all_ends_every_stream_on_this_loop(self) -> None:
        from surreal_orm_lite import live

        client = _FakeClient()
        first = live.register_subscriber(client, "one")
        second = live.register_subscriber(client, "two")
        live.close_all_subscribers()
        assert first.get_nowait() is live._STREAM_END
        assert second.get_nowait() is live._STREAM_END
        assert live._bucket() == {}

    @pytest.mark.asyncio
    async def test_close_all_on_an_empty_registry_is_a_no_op(self) -> None:
        from surreal_orm_lite import live

        live.close_all_subscribers()
        assert live._bucket() == {}

    @pytest.mark.asyncio
    async def test_registry_is_partitioned_by_event_loop(self) -> None:
        """A queue belongs to the loop that awaits it, so one loop must not see another's."""
        from surreal_orm_lite import live

        client = _FakeClient()
        live.register_subscriber(client, "mine")
        assert "mine" in live._bucket()

        # A separate thread, because a loop cannot be run from inside a running one.
        assert "mine" not in _in_another_loop(_bucket_keys)
        live.close_subscribers("mine")

    @pytest.mark.asyncio
    async def test_closed_loops_are_pruned(self) -> None:
        from surreal_orm_lite import live

        _in_another_loop(_register_and_leave)
        assert any(loop.is_closed() for loop in live._SUBSCRIBERS)
        live._prune_dead_loops()
        assert all(not loop.is_closed() for loop in live._SUBSCRIBERS)


def _in_another_loop(coro_factory: Any) -> Any:
    """Run *coro_factory* to completion on a brand-new loop in a separate thread."""
    import asyncio as _asyncio
    import threading

    box: dict[str, Any] = {}

    def _run() -> None:
        loop = _asyncio.new_event_loop()
        try:
            box["value"] = loop.run_until_complete(coro_factory())
        finally:
            loop.close()

    thread = threading.Thread(target=_run)
    thread.start()
    thread.join(timeout=10)
    return box.get("value")


async def _bucket_keys() -> list[str]:
    from surreal_orm_lite import live

    return list(live._bucket())


async def _register_and_leave() -> None:
    from surreal_orm_lite import live

    live.register_subscriber(_FakeClient(), "left-behind")


# ==================== v0.50.0 — the feed between the SDK and the ORM's queues (D18) ====================


class _OtherClient(_FakeClient):
    """A second connection, to move a reader onto (``rebind()``)."""


class TestLiveFeedUnit:
    """SDK 3.0 puts its own end markers in every queue it finds in ``live_queues``; the ORM registers a feed there,
    which forwards notifications (normalised) and drops everything else."""

    @pytest.mark.asyncio
    async def test_a_notification_is_forwarded_normalised(self) -> None:
        from surreal_orm_lite import live
        from surreal_orm_lite._sdk import Null

        queue: asyncio.Queue[Any] = asyncio.Queue()
        live._LiveFeed(queue).put_nowait({"action": "CREATE", "result": {"name": Null}})
        assert queue.get_nowait() == {"action": "CREATE", "result": {"name": None}}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("item", [object(), None, "CLOSED", ["x"]])
    async def test_anything_but_a_notification_is_dropped(self, item: Any) -> None:
        from surreal_orm_lite import live

        queue: asyncio.Queue[Any] = asyncio.Queue()
        live._LiveFeed(queue).put_nowait(item)
        assert queue.empty()

    @pytest.mark.asyncio
    async def test_register_puts_a_feed_in_the_sdk_registry_and_the_queue_in_the_orm_s(self) -> None:
        from surreal_orm_lite import live

        client = _FakeClient()
        queue = live.register_subscriber(client, "abc")
        (feed,) = client.live_queues["abc"]
        assert isinstance(feed, live._LiveFeed)
        assert feed.queue is queue
        assert live._bucket()["abc"] == [queue]
        live.close_subscribers("abc")

    @pytest.mark.asyncio
    async def test_unregister_removes_the_feed(self) -> None:
        from surreal_orm_lite import live

        client = _FakeClient()
        kept = live.register_subscriber(client, "abc")
        gone = live.register_subscriber(client, "abc")
        live.unregister_subscriber(client, "abc", gone)
        assert _fed(client, "abc") == [kept]
        live.unregister_subscriber(client, "abc", kept)
        assert "abc" not in client.live_queues
        assert "abc" not in live._bucket()

    @pytest.mark.asyncio
    async def test_an_sdk_end_marker_never_reaches_the_reader(self) -> None:
        from surreal_orm_lite import live

        client = _FakeClient()
        reader = live.open_stream(client, "abc")
        for feed in client.live_queues["abc"]:
            feed.put_nowait(object())  # what SDK 3.0 puts on a drop or a close
            feed.put_nowait({"action": "CREATE", "result": {"id": 1}})
        assert await asyncio.wait_for(anext(reader), timeout=1) == {"action": "CREATE", "result": {"id": 1}}
        await reader.aclose()

    @pytest.mark.asyncio
    async def test_rebind_moves_the_buffer_into_a_new_feed_on_the_new_client(self) -> None:
        from surreal_orm_lite import live

        old, new = _FakeClient(), _OtherClient()
        reader = live.open_stream(old, "before")
        old.live_queues["before"][0].put_nowait({"action": "CREATE", "result": {"n": 1}})

        reader.rebind(new, "after")

        assert "before" not in old.live_queues
        assert "before" not in live._bucket()
        (feed,) = new.live_queues["after"]
        assert isinstance(feed, live._LiveFeed)
        feed.put_nowait(object())
        feed.put_nowait({"action": "UPDATE", "result": {"n": 2}})
        assert await asyncio.wait_for(anext(reader), timeout=1) == {"action": "CREATE", "result": {"n": 1}}
        assert await asyncio.wait_for(anext(reader), timeout=1) == {"action": "UPDATE", "result": {"n": 2}}
        await reader.aclose()
        assert "after" not in new.live_queues


class TestOpenStreamGuards:
    @pytest.mark.asyncio
    async def test_refuses_an_sdk_connection_without_live_queues(self) -> None:
        """Degrading would silently drop `action`; a wrong answer is worse than an error."""
        from surreal_orm_lite import live

        with pytest.raises(SurrealDbError, match="live_queues"):
            live.open_stream(object(), "abc")

    @pytest.mark.asyncio
    async def test_subscribing_to_an_already_killed_uuid_ends_at_once(self) -> None:
        """Nothing can ever wake such a stream, so it must not park on the queue."""
        from surreal_orm_lite import live

        client = _FakeClient()
        live.register_subscriber(client, "gone")
        live.close_subscribers("gone")

        stream = live.open_stream(client, "gone")
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(stream.__anext__(), timeout=5)


@pytest.fixture(autouse=True)
def _clear_registry() -> Any:
    from surreal_orm_lite import live

    yield
    live._SUBSCRIBERS.clear()
    live._RECENTLY_KILLED.clear()


# ==================== E2E helpers ====================

TABLE = "Watched"


async def _define_table(client: Any, table: str = TABLE) -> None:
    """SurrealDB 3.x refuses a live query on an undefined table, so E2E tests define it."""
    await client.query(f"DEFINE TABLE {table} SCHEMALESS;", {})


async def _live_uuid() -> UUID:
    """Start a live query on ``Watched`` that no stream reads, and return its uuid.

    What ``await Watched.objects().live()`` gave until it was removed (#421): the queryset's ``LIVE SELECT`` sent on
    the current connection, so the ``subscribe_live()`` readers a test opens are the only ones on that uuid.
    """
    client = await SurrealDBConnectionManager.get_client()
    return await Watched.objects()._live_starter(False)(client)


async def _collect(stream: Any, count: int, timeout: float = 10.0) -> list[dict[str, Any]]:
    """Read ``count`` envelopes, failing the test rather than hanging if they never arrive."""

    async def _read() -> list[dict[str, Any]]:
        seen: list[dict[str, Any]] = []
        async for envelope in stream:
            seen.append(envelope)
            if len(seen) >= count:
                break
        return seen

    return await asyncio.wait_for(_read(), timeout=timeout)


async def _churn(client: Any, table: str = TABLE) -> None:
    """One create, one update and one delete — the three actions a live query reports."""
    created = await _client.query(client, f"CREATE {table}:one SET name = 'a';", {})
    assert created
    await client.query(f"UPDATE {table}:one SET name = 'b';", {})
    await client.query(f"DELETE {table}:one;", {})


# ==================== Task 2 — subscribe_live() and kill() ====================


class TestSubscribeLiveE2E:
    @pytest.mark.asyncio
    async def test_reports_create_update_and_delete(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            live_id = await _live_uuid()
            stream = SurrealDBConnectionManager.subscribe_live(live_id)
            try:
                await _churn(client)
                envelopes = await _collect(stream, 3)
            finally:
                await SurrealDBConnectionManager.kill(live_id)

        assert [e["action"] for e in envelopes] == [
            LiveAction.CREATE,
            LiveAction.UPDATE,
            LiveAction.DELETE,
        ]
        assert all(e["record"] is not None for e in envelopes)
        assert envelopes[0]["result"]["name"] == "a"
        assert envelopes[1]["result"]["name"] == "b"

    @pytest.mark.asyncio
    async def test_buffers_notifications_emitted_before_the_first_read(self) -> None:
        """A write between subscribe_live() and the first iteration must not be lost."""
        async with orm_client(TABLE) as client:
            await _define_table(client)
            live_id = await _live_uuid()
            stream = SurrealDBConnectionManager.subscribe_live(live_id)
            try:
                await client.query(f"CREATE {TABLE}:early SET name = 'early';", {})
                await asyncio.sleep(0.2)
                envelopes = await _collect(stream, 1)
            finally:
                await SurrealDBConnectionManager.kill(live_id)

        assert envelopes[0]["result"]["name"] == "early"

    @pytest.mark.asyncio
    async def test_kill_terminates_an_in_flight_stream(self) -> None:
        """The crux of the dual-line contract: 3.x sends KILLED, 2.6.x sends nothing."""
        async with orm_client(TABLE) as client:
            await _define_table(client)
            live_id = await _live_uuid()
            stream = SurrealDBConnectionManager.subscribe_live(live_id)

            async def _drain_to_exhaustion() -> int:
                seen = 0
                async for _ in stream:
                    seen += 1
                return seen

            consumer = asyncio.create_task(_drain_to_exhaustion())
            await asyncio.sleep(0.2)
            await SurrealDBConnectionManager.kill(live_id)
            # No timeout here would mean a hang; wait_for turns it into a failure.
            assert await asyncio.wait_for(consumer, timeout=10) == 0

    @pytest.mark.asyncio
    async def test_no_notification_arrives_after_kill(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            live_id = await _live_uuid()
            stream = SurrealDBConnectionManager.subscribe_live(live_id)
            await SurrealDBConnectionManager.kill(live_id)
            await client.query(f"CREATE {TABLE}:after SET name = 'after';", {})
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(stream.__anext__(), timeout=10)

    @pytest.mark.asyncio
    async def test_kill_of_an_unknown_uuid_is_a_no_op(self) -> None:
        from uuid import uuid4

        async with orm_client(TABLE):
            await SurrealDBConnectionManager.kill(uuid4())

    @pytest.mark.asyncio
    async def test_kill_is_idempotent(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            live_id = await _live_uuid()
            await SurrealDBConnectionManager.kill(live_id)
            await SurrealDBConnectionManager.kill(live_id)

    @pytest.mark.asyncio
    async def test_two_readers_both_receive_every_notification(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            live_id = await _live_uuid()
            first = SurrealDBConnectionManager.subscribe_live(live_id)
            second = SurrealDBConnectionManager.subscribe_live(live_id)
            try:
                await client.query(f"CREATE {TABLE}:shared SET name = 'shared';", {})
                both = await asyncio.gather(_collect(first, 1), _collect(second, 1))
            finally:
                await SurrealDBConnectionManager.kill(live_id)

        assert both[0][0]["action"] == LiveAction.CREATE
        assert both[1][0]["action"] == LiveAction.CREATE


# ==================== Task 3 — live() guards ====================


class TestLiveClauseGuards:
    """A clause a table-level live query cannot honour must be refused, never ignored."""

    @pytest.mark.parametrize(
        ("label", "build"),
        [
            ("select()", lambda qs: qs.select("name")),
            ("limit()", lambda qs: qs.limit(1)),
            ("offset()", lambda qs: qs.offset(1)),
            ("order_by()", lambda qs: qs.order_by("name")),
            ("values()", lambda qs: qs.values("name")),
        ],
    )
    @pytest.mark.asyncio
    async def test_rejects_unsupported_clause(self, label: str, build: Any) -> None:
        with pytest.raises(SurrealDbError) as excinfo:
            build(Watched.objects()).live()
        assert label in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_rejects_annotate(self) -> None:
        from surreal_orm_lite import Count

        with pytest.raises(SurrealDbError, match=r"annotate\(\)"):
            Watched.objects().annotate(total=Count("id")).live()

    @pytest.mark.asyncio
    async def test_names_every_offending_clause_at_once(self) -> None:
        """A caller who chained three unusable clauses should not have to fix them one by one."""
        with pytest.raises(SurrealDbError) as excinfo:
            Watched.objects().select("name").limit(2).order_by("name").live()
        message = str(excinfo.value)
        assert "select()" in message
        assert "limit()" in message
        assert "order_by()" in message

    def test_watch_rejects_the_same_clauses(self) -> None:
        with pytest.raises(SurrealDbError, match=r"select\(\)"):
            Watched.objects().select("name").watch()

    @pytest.mark.asyncio
    async def test_rejects_a_non_websocket_connection(self) -> None:
        """The SDK would raise a bare NotImplementedError; the ORM explains the requirement."""
        SurrealDBConnectionManager.set_connection(
            url="http://localhost:8000", user="root", password="root", namespace="ns", database="db"
        )
        try:
            with pytest.raises(SurrealDbError) as excinfo:
                await Watched.objects().live().start()
        finally:
            await SurrealDBConnectionManager.close_connection()
        message = str(excinfo.value)
        assert "WebSocket" in message
        assert "http://localhost:8000" in message


class TestLiveE2E:
    @pytest.mark.asyncio
    async def test_a_started_stream_has_a_uuid(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            stream = await Watched.objects().live().start()
            try:
                assert isinstance(stream.live_id, UUID)
            finally:
                await stream.stop()

    @pytest.mark.asyncio
    async def test_missing_table_diverges_by_server_line(self) -> None:
        """3.x refuses to watch an undefined table; 2.6.x accepts and stays silent.

        Both branches are asserted from one test so neither line can quietly stop being
        covered: whichever server is under test, something is checked.
        """
        async with orm_client(TABLE):
            try:
                stream = await Watched.objects().live().start()
            except SurrealDbNotFoundError as exc:
                # SurrealDB 3.x
                assert TABLE in str(exc)
                assert "DEFINE TABLE" in str(exc)
            else:
                # SurrealDB 2.6.x
                assert stream.live_id is not None
                await stream.stop()


# ==================== Task 4 — LiveStream / watch() ====================


class TestLiveStreamUnit:
    def test_is_inactive_before_start(self) -> None:
        stream = Watched.objects().watch()
        assert stream.is_active is False
        assert stream.live_id is None
        assert stream.table == TABLE

    @pytest.mark.asyncio
    async def test_stop_before_start_is_safe(self) -> None:
        await Watched.objects().watch().stop()

    @pytest.mark.asyncio
    async def test_iterating_before_start_ends_immediately(self) -> None:
        with pytest.raises(StopAsyncIteration):
            await Watched.objects().watch().__anext__()


class TestWatchE2E:
    @pytest.mark.asyncio
    async def test_yields_envelopes_and_exposes_the_handle(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            async with Watched.objects().watch() as stream:
                assert stream.is_active is True
                assert stream.live_id is not None
                await client.query(f"CREATE {TABLE}:w SET name = 'w';", {})
                envelopes = await _collect(stream, 1)
            assert stream.is_active is False
            assert stream.live_id is None

        assert envelopes[0]["action"] == LiveAction.CREATE
        assert envelopes[0]["result"]["name"] == "w"

    @pytest.mark.asyncio
    async def test_kills_the_subscription_on_exit(self) -> None:
        from surreal_orm_lite import live

        async with orm_client(TABLE) as client:
            await _define_table(client)
            async with Watched.objects().watch() as stream:
                live_id = stream.live_id
            assert live_id is not None
            # Already dead: a second kill is the documented no-op, and nothing is left reading.
            await SurrealDBConnectionManager.kill(live_id)
            assert str(live_id) not in live._bucket()

    @pytest.mark.asyncio
    async def test_kills_the_subscription_when_the_body_raises(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            stream = Watched.objects().watch()
            with pytest.raises(RuntimeError):
                async with stream:
                    raise RuntimeError("boom")
            assert stream.is_active is False

    @pytest.mark.asyncio
    async def test_double_start_is_a_no_op(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            stream = Watched.objects().watch()
            async with stream:
                first = stream.live_id
                await stream.start()
                assert stream.live_id == first


# ==================== Task 5 — SDK coupling guard and exports ====================


class TestSdkCouplingE2E:
    @pytest.mark.asyncio
    async def test_connection_still_exposes_live_queues(self) -> None:
        """The ORM reads every envelope out of this registry (through its own feed, ``live._LiveFeed``). If a future
        SDK drops the attribute, the ORM degrades silently — this test makes that change loud instead."""
        from surreal_orm_lite.live import _sdk_queues

        async with orm_client(TABLE) as client:
            assert _sdk_queues(client) is not None

    @pytest.mark.asyncio
    async def test_sdk_subscribe_live_yields_the_whole_envelope(self) -> None:
        """SDK 2.0's ``subscribe_live()`` yielded ``ret["result"]`` only, which is why the ORM read the registry
        itself. SDK 3.0 yields the whole envelope, action included: moving the ORM onto it (and onto the SDK's own
        replay) is the connection-resilience epic (#422). Until then this pins the SDK behaviour that move relies on."""
        async with orm_client(TABLE) as client:
            await _define_table(client)
            live_id = await _live_uuid()
            try:
                generator = await client.subscribe_live(live_id)
                await client.query(f"CREATE {TABLE}:sdk SET name = 'sdk';", {})
                payload = await asyncio.wait_for(generator.__anext__(), timeout=10)
            finally:
                await SurrealDBConnectionManager.kill(live_id)
        assert payload["action"] == "CREATE", payload
        assert payload["result"]["name"] == "sdk", payload


class TestSdkLayout:
    """What the feed relies on in SDK 3.0's WebSocket connection (spec §5.8): a ``live_queues`` dict attribute, on
    whose entries the SDK only ever calls ``put_nowait``, and a ``recv_task`` that is an ``asyncio.Task``."""

    def test_the_sdk_only_puts_into_the_live_queues(self) -> None:
        import ast
        import inspect
        import textwrap

        from surreal_orm_lite._sdk import SdkAsyncWsConnection

        tree = ast.parse(textwrap.dedent(inspect.getsource(inspect.getmodule(SdkAsyncWsConnection))))  # type: ignore[arg-type]
        bound: set[str] = set()  # names a ``for`` binds to live_queues values, or to items of those
        called: set[str] = set()
        for loop in ast.walk(tree):
            if not isinstance(loop, (ast.For, ast.AsyncFor)):
                continue
            source = ast.unparse(loop.iter)
            if "live_queues" not in source and not (isinstance(loop.iter, ast.Name) and loop.iter.id in bound):
                continue
            targets = {node.id for node in ast.walk(loop.target) if isinstance(node, ast.Name)}
            bound |= targets
            for node in ast.walk(loop):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in targets
                ):
                    called.add(node.func.attr)
        assert called == {"put_nowait"}, (
            f"SDK 3.0 now calls {sorted(called - {'put_nowait'})} on the queues in live_queues: "
            "the ORM's _LiveFeed only implements put_nowait"
        )

    @pytest.mark.asyncio
    async def test_live_queues_is_a_dict_and_recv_task_a_task(self) -> None:
        async with orm_client(TABLE) as client:
            assert isinstance(client.live_queues, dict)
            assert isinstance(client.recv_task, asyncio.Task)


class TestExports:
    def test_live_symbols_are_public(self) -> None:
        import surreal_orm_lite

        assert surreal_orm_lite.LiveAction is LiveAction
        assert "LiveAction" in surreal_orm_lite.__all__
        assert "LiveStream" in surreal_orm_lite.__all__


# ==================== Connection teardown must release readers ====================


class TestTeardownEndsStreamsE2E:
    """A reader parked on the queue only wakes if something wakes it.

    Nothing in the SDK reports a closed WebSocket to a live-query subscriber: its receive task
    catches the close and never touches ``live_queues``. So every ORM path that takes the
    connection away has to end the streams itself, or an application's ordinary shutdown leaves
    a permanently wedged task behind and the server-side subscription is never killed.
    """

    @pytest.mark.asyncio
    async def test_close_connection_ends_an_open_stream(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            live_id = await _live_uuid()
            stream = SurrealDBConnectionManager.subscribe_live(live_id)

            async def consume() -> str:
                async for _ in stream:
                    pass
                return "ended"

            consumer = asyncio.create_task(consume())
            await asyncio.sleep(0.2)
            await SurrealDBConnectionManager.close_connection()
            assert await asyncio.wait_for(consumer, timeout=10) == "ended"

    @pytest.mark.asyncio
    async def test_close_connection_releases_a_watch_block(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)

            async def watch_forever() -> str:
                async with Watched.objects().watch() as stream:
                    async for _ in stream:
                        pass
                return "exited"

            watcher = asyncio.create_task(watch_forever())
            await asyncio.sleep(0.3)
            await SurrealDBConnectionManager.close_connection()
            assert await asyncio.wait_for(watcher, timeout=10) == "exited"

    @pytest.mark.asyncio
    async def test_close_all_connections_ends_an_open_stream(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            live_id = await _live_uuid()
            stream = SurrealDBConnectionManager.subscribe_live(live_id)

            async def consume() -> str:
                async for _ in stream:
                    pass
                return "ended"

            consumer = asyncio.create_task(consume())
            await asyncio.sleep(0.2)
            await SurrealDBConnectionManager.close_all_connections()
            assert await asyncio.wait_for(consumer, timeout=10) == "ended"


# ==================== Error paths a mis-sequenced caller hits ====================


class TestLiveErrorPathsE2E:
    @pytest.mark.asyncio
    async def test_subscribe_live_without_a_connection_explains_itself(self) -> None:
        from tests.conftest import _ws_url

        # A WebSocket URL configured here, not inherited: an earlier test may have unset the
        # connection or left an http:// URL, and the message under test is the one for a ws://
        # URL with no client on this event loop.
        SurrealDBConnectionManager.set_connection(url=_ws_url(), user="root", password="root", namespace="ns", database="db")
        await SurrealDBConnectionManager.close_connection()
        with pytest.raises(SurrealDbError) as excinfo:
            SurrealDBConnectionManager.subscribe_live("00000000-0000-0000-0000-000000000000")
        message = str(excinfo.value)
        assert "event loop" in message
        assert "watch()" in message

    @pytest.mark.asyncio
    async def test_a_kill_failure_that_is_not_an_unknown_uuid_is_reported(self) -> None:
        """Only "no such live query" is swallowed; anything else must reach the caller."""

        class _AngryClient:
            live_queues: dict[str, Any] = {}

            async def kill(self, query_uuid: Any) -> None:
                raise RuntimeError("connection reset by peer")

        async with orm_client(TABLE):
            original = vars(SurrealDBConnectionManager)["_cached_client"]
            SurrealDBConnectionManager._cached_client = classmethod(  # type: ignore[method-assign,assignment]
                lambda cls: _AngryClient()
            )
            try:
                with pytest.raises(SurrealDbError, match="Failed to kill live query"):
                    await SurrealDBConnectionManager.kill("11111111-1111-1111-1111-111111111111")
            finally:
                SurrealDBConnectionManager._cached_client = original  # type: ignore[method-assign]

    @pytest.mark.asyncio
    async def test_a_failed_kill_still_releases_the_readers(self) -> None:
        """The sentinel is pushed in a `finally`, so a broken connection cannot wedge a reader."""

        class _AngryClient:
            live_queues: dict[str, Any] = {}

            async def kill(self, query_uuid: Any) -> None:
                raise RuntimeError("connection reset by peer")

        from surreal_orm_lite import live

        async with orm_client(TABLE):
            queue = live.register_subscriber(_AngryClient(), "22222222-2222-2222-2222-222222222222")
            original = vars(SurrealDBConnectionManager)["_cached_client"]
            SurrealDBConnectionManager._cached_client = classmethod(  # type: ignore[method-assign,assignment]
                lambda cls: _AngryClient()
            )
            try:
                with pytest.raises(SurrealDbError):
                    await SurrealDBConnectionManager.kill("22222222-2222-2222-2222-222222222222")
            finally:
                SurrealDBConnectionManager._cached_client = original  # type: ignore[method-assign]
            assert queue.get_nowait() is live._STREAM_END


# ==================== PR #184 review — lifecycle and guard defects ====================


class TestKillWithoutAConnectionE2E:
    """A uuid cannot be live on a connection that no longer exists, so ``kill()`` must never
    open one to deliver a KILL that the new socket could not own anyway."""

    @pytest.mark.asyncio
    async def test_watch_exit_after_close_connection_does_not_reconnect(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)

            started = asyncio.Event()

            async def watch_forever() -> None:
                async with Watched.objects().watch() as stream:
                    started.set()
                    async for _ in stream:
                        pass

            watcher = asyncio.create_task(watch_forever())
            # Closed once the stream is open, never on a timer: a close landing during the start is another case
            # (the two tests below), and a loaded CI runner can take longer than any fixed delay to start it.
            waiting = asyncio.ensure_future(started.wait())
            await asyncio.wait({watcher, waiting}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
            waiting.cancel()
            assert started.is_set(), watcher.exception() if watcher.done() else "the stream did not start"
            await SurrealDBConnectionManager.close_connection()
            await asyncio.wait_for(watcher, timeout=10)
            assert SurrealDBConnectionManager.is_connected() is False

    @pytest.mark.asyncio
    async def test_live_answer_landing_during_close_connection_fails_the_start(self) -> None:
        """The server answers the ``LIVE SELECT`` while ``close_connection()`` is closing the socket: the
        teardown has already released the connection's readers, so the start must fail instead of opening a
        stream nothing would ever end (it used to wait forever)."""
        async with orm_client(TABLE) as client:
            await _define_table(client)
            stream = Watched.objects().watch()
            real_start = stream._starter
            answered = asyncio.Event()

            async def late_answer(sdk_client: Any) -> UUID:
                live_id = await real_start(sdk_client)
                answered.set()
                while SurrealDBConnectionManager.is_connected():
                    await asyncio.sleep(0)
                return live_id

            stream._starter = late_answer

            async def watch_forever() -> None:
                async with stream:
                    async for _ in stream:
                        pass

            watcher = asyncio.create_task(watch_forever())
            await asyncio.wait_for(answered.wait(), timeout=10)
            await SurrealDBConnectionManager.close_connection()
            with pytest.raises(SurrealDbConnectionError, match=r"close_connection\(\)") as caught:
                await asyncio.wait_for(watcher, timeout=10)
            assert caught.value.retryable is False
            assert stream.is_active is False
            assert SurrealDBConnectionManager.is_connected() is False

    @pytest.mark.asyncio
    async def test_close_connection_during_watch_start_fails_the_start_and_does_not_reconnect(self) -> None:
        """What CI met on a loaded runner: ``close_connection()`` landing while the stream's start is still waiting
        for its answer. The start fails with the connection error, and nothing reopens a connection."""
        async with orm_client(TABLE) as client:
            await _define_table(client)
            stream = Watched.objects().watch()
            real_start = stream._starter
            sent = asyncio.Event()

            async def slow_start(sdk_client: Any) -> UUID:
                sent.set()
                await _client.query(sdk_client, "SLEEP 3s;")
                return await real_start(sdk_client)

            stream._starter = slow_start

            async def watch_once() -> None:
                async with stream:
                    pytest.fail("the stream must not start on a connection closed under it")

            watcher = asyncio.create_task(watch_once())
            await asyncio.wait_for(sent.wait(), timeout=10)
            await asyncio.sleep(0.2)
            await SurrealDBConnectionManager.close_connection()
            with pytest.raises(SurrealDbConnectionError):
                await asyncio.wait_for(watcher, timeout=10)
            assert stream.is_active is False
            assert SurrealDBConnectionManager.is_connected() is False

    @pytest.mark.asyncio
    async def test_unset_connection_does_not_mask_the_body_exception(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            with pytest.raises(ValueError, match="body error"):
                async with Watched.objects().watch():
                    await SurrealDBConnectionManager.unset_connection()
                    raise ValueError("body error")

    @pytest.mark.asyncio
    async def test_kill_with_no_cached_client_still_releases_readers(self) -> None:
        from surreal_orm_lite import live

        async with orm_client(TABLE):
            queue = live.register_subscriber(_FakeClient(), "33333333-3333-3333-3333-333333333333")
            await SurrealDBConnectionManager.close_connection()
            live.register_subscriber(_FakeClient(), "33333333-3333-3333-3333-333333333333")
            await SurrealDBConnectionManager.kill("33333333-3333-3333-3333-333333333333")
            assert queue.get_nowait() is live._STREAM_END
            assert SurrealDBConnectionManager.is_connected() is False


class TestFailedKillE2E:
    @pytest.mark.asyncio
    async def test_a_failed_kill_does_not_mark_the_uuid_dead(self) -> None:
        """The subscription is still running on the server, so a retry must be able to
        re-attach to it — and the notifications it sends must still be delivered."""
        from surreal_orm_lite import live

        class _AngryClient:
            live_queues: dict[str, Any] = {}

            async def kill(self, query_uuid: Any) -> None:
                raise RuntimeError("connection reset by peer")

        async with orm_client(TABLE) as client:
            await _define_table(client)
            live_id = await _live_uuid()
            original = vars(SurrealDBConnectionManager)["_cached_client"]
            SurrealDBConnectionManager._cached_client = classmethod(  # type: ignore[method-assign,assignment]
                lambda cls: _AngryClient()
            )
            try:
                with pytest.raises(SurrealDbError):
                    await SurrealDBConnectionManager.kill(live_id)
            finally:
                SurrealDBConnectionManager._cached_client = original  # type: ignore[method-assign]

            assert str(live_id) not in live._killed()
            stream = SurrealDBConnectionManager.subscribe_live(live_id)
            try:
                await client.query(f"CREATE {TABLE}:retry SET name = 'retry';", {})
                envelopes = await _collect(stream, 1)
            finally:
                await SurrealDBConnectionManager.kill(live_id)
        assert envelopes[0]["result"]["name"] == "retry"


class _FakeSocket:
    """The transport of a :class:`_DroppingClient`: records that it was closed — and, when given
    a reader to *watch*, whether that reader had already been released by then."""

    def __init__(self) -> None:
        self.closed = False
        self.watched: asyncio.Queue[Any] | None = None
        self.released_before_close: bool | None = None

    async def close(self) -> None:
        if self.watched is not None:
            self.released_before_close = not self.watched.empty()
        self.closed = True


class _DroppingClient:
    """An SDK-shaped WebSocket client whose connection drops while a KILL is in flight (issue #266).

    The SDK's receive loop ends on the drop and cancels the pending request; the request's own
    cleanup then finds its id gone from the cleared map and raises a ``KeyError`` over the
    cancellation (surrealdb 2.0.0). With ``cancelled=True`` the KILL instead waits until the calling
    task is cancelled, and the drop surfaces then — the SDK hiding the caller's cancellation.
    """

    def __init__(self, *, cancelled: bool = False) -> None:
        self.live_queues: dict[str, Any] = {}
        self.socket = _FakeSocket()
        self.waiting = asyncio.Event()
        self._cancelled = cancelled
        self._dropped = asyncio.Event()
        self.recv_task: asyncio.Task[Any] = asyncio.get_running_loop().create_task(self._dropped.wait())

    async def close(self) -> None:
        """SDK 3.0's ``close()`` tears the transport down (the ORM retires a dropped client with it)."""
        await self.socket.close()

    async def kill(self, query_uuid: Any) -> None:
        cancellation: BaseException = asyncio.CancelledError()
        if self._cancelled:
            self.waiting.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as exc:
                cancellation = exc
        self._dropped.set()
        await self.recv_task
        error = KeyError(str(query_uuid))
        error.__context__ = cancellation
        raise error


class _ClosingClient(_DroppingClient):
    """The transport reports the drop a moment before the SDK's receive loop has ended."""

    def __init__(self, *, ends: bool = True) -> None:
        super().__init__()
        self._ends = ends

    async def kill(self, query_uuid: Any) -> None:
        if self._ends:
            asyncio.get_running_loop().call_later(0.05, self._dropped.set)
        raise ConnectionResetError("connection reset by peer")


class TestKillOnADroppedConnectionUnit:
    """Issue #266: a KILL caught by a drop is a lost connection, not a refusal — the live query
    died with the socket. Driven with fakes, so each ordering can be produced on demand."""

    UUID = "44444444-4444-4444-4444-444444444444"

    @staticmethod
    def _serve(monkeypatch: pytest.MonkeyPatch, client: Any) -> None:
        SurrealDBConnectionManager.set_connection(
            url="ws://unused.invalid/rpc",
            user="root",
            password="root",
            namespace="ns",
            database="db",
            reconnect=False,
            renew_access=False,
        )
        monkeypatch.setattr(SurrealDBConnectionManager, "_cached_client", classmethod(lambda cls: client))

    @pytest.mark.asyncio
    async def test_a_kill_caught_by_a_drop_marks_the_uuid_dead(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from surreal_orm_lite import live

        client = _DroppingClient()
        self._serve(monkeypatch, client)
        queue = live.register_subscriber(client, self.UUID)

        await SurrealDBConnectionManager.kill(self.UUID)

        assert self.UUID in live._killed()
        assert queue.get_nowait() is live._STREAM_END
        assert client.socket.closed is True, "a receive loop can end with the socket still open"

    @pytest.mark.asyncio
    async def test_a_kill_caught_by_a_drop_releases_the_reader_before_closing_the_socket(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Closing the dead socket can yield the loop (``wait_for`` always does on Python 3.11). A
        resubscribe woken by the same drop runs then: it must find the reader gone, or it opens a
        connection for a subscription that is being torn down."""
        from surreal_orm_lite import live

        client = _DroppingClient()
        self._serve(monkeypatch, client)
        client.socket.watched = live.register_subscriber(client, self.UUID)

        await SurrealDBConnectionManager.kill(self.UUID)

        assert client.socket.released_before_close is True

    @pytest.mark.asyncio
    async def test_a_kill_on_a_dead_client_releases_the_reader_before_closing_the_socket(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from surreal_orm_lite import live

        client = _DroppingClient()
        client._dropped.set()
        await client.recv_task  # the SDK has noticed the drop: the client is dead before the KILL
        self._serve(monkeypatch, client)
        client.socket.watched = live.register_subscriber(client, self.UUID)

        await SurrealDBConnectionManager.kill(self.UUID)

        assert self.UUID in live._killed()
        assert client.socket.released_before_close is True

    @pytest.mark.asyncio
    async def test_a_cancelled_kill_stays_cancelled_when_the_sdk_hides_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from surreal_orm_lite import live

        client = _DroppingClient(cancelled=True)
        self._serve(monkeypatch, client)
        queue = live.register_subscriber(client, self.UUID)

        task = asyncio.create_task(SurrealDBConnectionManager.kill(self.UUID))
        await asyncio.wait_for(client.waiting.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert queue.get_nowait() is live._STREAM_END

    @pytest.mark.asyncio
    async def test_a_transport_error_waits_for_the_receive_loop_to_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from surreal_orm_lite import live

        client = _ClosingClient()
        self._serve(monkeypatch, client)

        await SurrealDBConnectionManager.kill(self.UUID)

        assert self.UUID in live._killed()
        assert client.recv_task.done()

    @pytest.mark.asyncio
    async def test_a_transport_error_on_a_connection_that_stays_up_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from surreal_orm_lite import connection_manager, live

        monkeypatch.setattr(connection_manager, "_DROP_SETTLE_TIMEOUT", 0.05)
        client = _ClosingClient(ends=False)
        self._serve(monkeypatch, client)

        with pytest.raises(SurrealDbError, match="Failed to kill live query"):
            await SurrealDBConnectionManager.kill(self.UUID)
        assert self.UUID not in live._killed()
        client.recv_task.cancel()


class TestCancelledReadE2E:
    @pytest.mark.asyncio
    async def test_a_timed_out_read_leaves_the_stream_alive(self) -> None:
        """``asyncio.wait_for(anext(stream), timeout)`` is the ordinary polling idiom; one quiet
        tick must not end the stream while ``is_active`` keeps reporting ``True``."""
        async with orm_client(TABLE) as client:
            await _define_table(client)
            async with Watched.objects().watch() as stream:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(stream.__anext__(), timeout=0.3)
                assert stream.is_active is True
                await client.query(f"CREATE {TABLE}:later SET name = 'later';", {})
                envelope = await asyncio.wait_for(stream.__anext__(), timeout=10)
        assert envelope["action"] == LiveAction.CREATE
        assert envelope["result"]["name"] == "later"

    @pytest.mark.asyncio
    async def test_a_timed_out_read_on_subscribe_live_leaves_it_alive(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            live_id = await _live_uuid()
            stream = SurrealDBConnectionManager.subscribe_live(live_id)
            try:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(stream.__anext__(), timeout=0.3)
                await client.query(f"CREATE {TABLE}:poll SET name = 'poll';", {})
                envelope = await asyncio.wait_for(stream.__anext__(), timeout=10)
            finally:
                await SurrealDBConnectionManager.kill(live_id)
        assert envelope["result"]["name"] == "poll"

    @pytest.mark.asyncio
    async def test_aclose_detaches_the_reader(self) -> None:
        async with orm_client(TABLE) as client:
            await _define_table(client)
            live_id = await _live_uuid()
            stream = SurrealDBConnectionManager.subscribe_live(live_id)
            await stream.aclose()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(stream.__anext__(), timeout=5)
            assert not client.live_queues.get(str(live_id))
            await SurrealDBConnectionManager.kill(live_id)


class TestReviewGuards:
    @pytest.mark.asyncio
    async def test_rejects_a_transaction(self) -> None:
        """A live query cannot run inside a transaction; accepting ``objects(tx=)`` would run
        it outside the transaction without saying so."""
        qs = Watched.objects()
        qs._tx = object()
        with pytest.raises(SurrealDbError, match=r"objects\(tx=\)"):
            qs.live()

    @pytest.mark.asyncio
    async def test_subscribe_live_on_http_names_the_transport(self) -> None:
        """The fix is a ws:// URL, not a different SDK build — the message must say so."""
        SurrealDBConnectionManager.set_connection(
            url="http://localhost:8000", user="root", password="root", namespace="ns", database="db"
        )
        try:
            with pytest.raises(SurrealDbError, match="WebSocket"):
                SurrealDBConnectionManager.subscribe_live("00000000-0000-0000-0000-000000000000")
        finally:
            await SurrealDBConnectionManager.close_connection()

    def test_missing_table_error_keeps_the_server_wording(self) -> None:
        from surreal_orm_lite.live import missing_table_error

        err = missing_table_error(RuntimeError("The table 'x' does not exist"), "x")
        assert "The table 'x' does not exist" in str(err)


class TestCrossLoopTeardown:
    @pytest.mark.asyncio
    async def test_close_all_connections_releases_another_loops_reader(self) -> None:
        """#163 supports a loop per thread; tearing everything down must wake readers there too."""
        import threading

        from surreal_orm_lite import live

        parked = threading.Event()
        result: dict[str, Any] = {}

        async def read_on_other_loop() -> None:
            queue = live.register_subscriber(_FakeClient(), "44444444-4444-4444-4444-444444444444")
            parked.set()
            result["item"] = await asyncio.wait_for(queue.get(), timeout=10)

        def run() -> None:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(read_on_other_loop())
            except BaseException as exc:  # noqa: BLE001 - reported through `result`
                result["error"] = exc
            finally:
                loop.close()

        thread = threading.Thread(target=run)
        thread.start()
        assert await asyncio.to_thread(parked.wait, 10)
        await SurrealDBConnectionManager.close_all_connections()
        await asyncio.to_thread(thread.join, 15)
        assert "error" not in result, result.get("error")
        assert result["item"] is live._STREAM_END
