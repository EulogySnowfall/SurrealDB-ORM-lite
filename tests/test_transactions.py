import asyncio
import contextlib
import os
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import field_serializer
from pydantic_core import PydanticSerializationError
from surrealdb import RecordID

from surreal_orm_lite import (
    BaseSurrealEdge,
    BaseSurrealModel,
    Computed,
    Index,
    ReconnectPolicy,
    Subquery,
    SurrealConfigDict,
    SurrealDBConnectionManager,
    SurrealFunc,
    _client,
    _sdk,
    computed,
)
from surreal_orm_lite._sdk import Features, UnsupportedFeatureError
from surreal_orm_lite.concurrency import is_conflict_error
from surreal_orm_lite.exceptions import SurrealDbConflictError, SurrealDbConnectionError, SurrealDbError
from surreal_orm_lite.signals import post_delete, post_save
from surreal_orm_lite.transaction import (
    _CANCELLED_AFTER_FAILURE,
    _DROPPED_DURING_TRANSACTION,
    BufferedTransaction,
    InteractiveTransaction,
    Transaction,
)
from tests._proxy import CuttableProxy
from tests._readme_tables import assert_server_header_sentence
from tests.conftest import orm_client


def test_transaction_is_exported() -> None:
    import surreal_orm_lite

    assert surreal_orm_lite.Transaction is Transaction
    assert "Transaction" in surreal_orm_lite.__all__


def test_tx_subclasses_exported() -> None:
    import surreal_orm_lite

    assert surreal_orm_lite.BufferedTransaction is BufferedTransaction
    assert surreal_orm_lite.InteractiveTransaction is InteractiveTransaction


@pytest.mark.asyncio
async def test_add_namespaces_variables() -> None:
    tx = BufferedTransaction()
    a, b = RecordID("User", "a"), RecordID("User", "b")
    await tx.add("CREATE $rid CONTENT $data;", {"rid": a, "data": {"n": 1}})
    await tx.add("UPDATE $rid MERGE $data;", {"rid": b, "data": {"n": 2}})
    # Each call's vars are renamed with a per-statement prefix to avoid collisions.
    assert tx.variables == {"t0_rid": a, "t0_data": {"n": 1}, "t1_rid": b, "t1_data": {"n": 2}}
    assert tx.statements == [
        "CREATE $t0_rid CONTENT $t0_data;",
        "UPDATE $t1_rid MERGE $t1_data;",
    ]


@pytest.mark.asyncio
async def test_build_query_wraps_in_transaction() -> None:
    tx = BufferedTransaction()
    await tx.add("CREATE $rid CONTENT $data;", {"rid": RecordID("User", "a"), "data": {"n": 1}})
    query = tx.build_query()
    assert query == "BEGIN TRANSACTION;\nCREATE $t0_rid CONTENT $t0_data;\nCOMMIT TRANSACTION;"


def test_build_query_empty_raises() -> None:
    tx = BufferedTransaction()
    with pytest.raises(ValueError, match="empty transaction"):
        tx.build_query()


@pytest.mark.asyncio
async def test_is_empty() -> None:
    tx = BufferedTransaction()
    assert tx.is_empty is True
    await tx.add("DELETE User:a;", None)
    assert tx.is_empty is False


def test_raise_for_status_ok_does_nothing() -> None:
    # Shape captured from query_raw() on a successful transaction.
    raw = {
        "result": [
            {"result": None, "status": "OK"},
            {"result": [{"id": "TxUser:ok"}], "status": "OK"},
            {"result": None, "status": "OK"},
        ]
    }
    Transaction.raise_for_status(raw)  # must not raise


def test_raise_for_status_raises_root_cause() -> None:
    # Shape captured from query_raw() on a failed transaction (duplicate create).
    raw = {
        "result": [
            {"result": None, "status": "OK"},
            {
                "details": {"kind": "NotExecuted"},
                "result": "The query was not executed due to a failed transaction",
                "status": "ERR",
            },
            {
                # Real SurrealDB 3.1.3 shape: kind at top level, details.kind == "Record".
                "kind": "AlreadyExists",
                "details": {"kind": "Record", "details": {"id": "probe:c"}},
                "result": "Database record `probe:c` already exists",
                "status": "ERR",
            },
            {
                "details": {"kind": "NotExecuted"},
                "result": "Cannot COMMIT: the transaction was aborted due to a prior error",
                "status": "ERR",
            },
        ]
    }
    with pytest.raises(SurrealDbError, match="already exists"):
        Transaction.raise_for_status(raw)


def test_raise_for_status_rejects_unrecognized_shape() -> None:
    # Defensive: a response missing "result" (or where "result" isn't a list) must NOT
    # be treated as success — that would silently report a failed transaction as
    # committed if a server version ever returned a top-level error envelope.
    with pytest.raises(SurrealDbError, match="the server refused the query: auth failed"):
        Transaction.raise_for_status({"error": {"message": "auth failed"}})
    with pytest.raises(SurrealDbError, match="unrecognized"):
        Transaction.raise_for_status({"result": None})
    with pytest.raises(SurrealDbError, match="unrecognized"):
        Transaction.raise_for_status(None)


def test_raise_for_status_types_conflict() -> None:
    # Real 3.x buffered conflict shape: ALL ERR statements are NotExecuted, the
    # real cause ("Cannot COMMIT: Transaction conflict ... can be retried") is last.
    raw = {
        "result": [
            {"result": None, "status": "OK"},
            {
                "details": {"kind": "NotExecuted"},
                "result": "The query was not executed due to a failed transaction",
                "status": "ERR",
            },
            {
                "details": {"kind": "NotExecuted"},
                "result": "The query was not executed due to a failed transaction",
                "status": "ERR",
            },
            {
                "details": {"kind": "NotExecuted"},
                "result": "Cannot COMMIT: Transaction conflict: Write conflict, retry the transaction. This transaction can be retried",
                "status": "ERR",
            },
        ]
    }
    with pytest.raises(SurrealDbConflictError, match="can be retried"):
        Transaction.raise_for_status(raw)


def test_raise_for_status_bare_filler_without_details_surfaces_cause() -> None:
    # Defensive: if a server ever drops `details` on filler statements, the selector
    # must still skip the bare filler and surface the substantive cause.
    raw = {
        "result": [
            {"result": "The query was not executed due to a failed transaction", "status": "ERR"},
            {"result": "Cannot COMMIT: a concrete server error", "status": "ERR"},
        ]
    }
    with pytest.raises(SurrealDbError, match="a concrete server error"):
        Transaction.raise_for_status(raw)


def test_raise_for_status_types_single_err_conflict_26() -> None:
    # Real 2.6.5 shape: a single ERR statement (no `details`) whose message prefixes the
    # filler then appends the retryable cause. Must be typed as a conflict.
    raw = {
        "result": [
            {
                "result": "The query was not executed due to a failed transaction. Failed to commit transaction due to a read or write conflict. This transaction can be retried",
                "status": "ERR",
            }
        ]
    }
    with pytest.raises(SurrealDbConflictError, match="can be retried"):
        Transaction.raise_for_status(raw)


def test_raise_for_status_surfaces_cause_not_filler() -> None:
    # Even for a non-conflict failure where the real cause is a later NotExecuted
    # statement, surface the cause, not the generic filler.
    raw = {
        "result": [
            {
                "details": {"kind": "NotExecuted"},
                "result": "The query was not executed due to a failed transaction",
                "status": "ERR",
            },
            {
                "details": {"kind": "NotExecuted"},
                "result": "Cannot COMMIT: some other server error",
                "status": "ERR",
            },
        ]
    }
    with pytest.raises(SurrealDbError, match="some other server error") as ei:
        Transaction.raise_for_status(raw)
    assert not isinstance(ei.value, SurrealDbConflictError)  # not a conflict


@pytest.mark.asyncio
async def test_interactive_commit_wraps_conflict() -> None:
    class _ConflictOnCommit:
        async def commit(self, txn_id: Any) -> None:
            raise RuntimeError("Transaction conflict: Write conflict, retry the transaction. This transaction can be retried")

        async def cancel(self, txn_id: Any) -> None:
            return None

    with pytest.raises(SurrealDbConflictError):
        await InteractiveTransaction(_ConflictOnCommit(), "TXN").commit()


@pytest.mark.asyncio
async def test_interactive_commit_passes_non_conflict_through() -> None:
    class _BoomOnCommit:
        async def commit(self, txn_id: Any) -> None:
            raise RuntimeError("disk on fire")

        async def cancel(self, txn_id: Any) -> None:
            return None

    with pytest.raises(RuntimeError, match="disk on fire"):
        await InteractiveTransaction(_BoomOnCommit(), "TXN").commit()


@pytest.mark.asyncio
async def test_fire_post_commit_runs_callbacks_in_order() -> None:
    tx = BufferedTransaction()
    seen: list[int] = []

    async def cb(n: int) -> None:
        seen.append(n)

    tx.enqueue_post_commit(lambda: cb(1))
    tx.enqueue_post_commit(lambda: cb(2))
    tx.enqueue_post_commit(lambda: cb(3))
    await tx.fire_post_commit()
    assert seen == [1, 2, 3]


@pytest.mark.asyncio
async def test_fire_post_commit_first_raise_skips_rest() -> None:
    # Documented contract: the first callback that raises propagates the exception;
    # remaining callbacks are NOT invoked. The commit is already durable at this point
    # — we don't try to keep going on partial state.
    tx = BufferedTransaction()
    seen: list[int] = []

    async def cb(n: int) -> None:
        seen.append(n)

    async def boom() -> None:
        raise RuntimeError("handler crashed")

    tx.enqueue_post_commit(lambda: cb(1))
    tx.enqueue_post_commit(boom)
    tx.enqueue_post_commit(lambda: cb(3))  # must NOT run
    with pytest.raises(RuntimeError, match="handler crashed"):
        await tx.fire_post_commit()
    assert seen == [1]


@pytest.mark.asyncio
async def test_add_namespacing_respects_word_boundary() -> None:
    # A var name that is a prefix of another must not be corrupted by the rename.
    tx = BufferedTransaction()
    await tx.add("UPDATE t SET a = $id, b = $identity;", {"id": 1, "identity": 2})
    assert tx.statements == ["UPDATE t SET a = $t0_id, b = $t0_identity;"]
    assert tx.variables == {"t0_id": 1, "t0_identity": 2}


@pytest.mark.asyncio
async def test_add_renames_in_one_pass() -> None:
    # Each $name is renamed once: a variable named like a renamed one is not renamed twice, and the parameters
    # that are not variables ($this, $value) are left alone.
    tx = BufferedTransaction()
    await tx.add("RETURN [$a, $t0_a, $this, $value];", {"a": 1, "t0_a": 2})
    assert tx.statements == ["RETURN [$t0_a, $t0_t0_a, $this, $value];"]
    assert tx.variables == {"t0_a": 1, "t0_t0_a": 2}


@pytest.mark.asyncio
async def test_buffered_run_read_raises() -> None:
    tx = BufferedTransaction()
    assert tx.is_interactive is False
    with pytest.raises(SurrealDbError, match="3.x"):
        await tx.run_read("SELECT * FROM User;", {})


class _FakeTxnClient:
    """Async client double for InteractiveTransaction (records txn_id usage)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.read_rows: list[Any] = [{"id": "User:1", "name": "x"}]
        self.write_envelope: dict[str, Any] = {"result": [{"status": "OK", "result": [{"id": "User:1"}]}]}
        self.err_envelope: dict[str, Any] | None = None

    async def query_raw(self, sql: str, params: Any = None, session_id: Any = None, txn_id: Any = None) -> dict[str, Any]:
        self.calls.append(("query_raw", txn_id))
        if self.err_envelope is not None and "CREATE" in sql:
            return self.err_envelope
        return self.write_envelope

    async def query(self, sql: str, vars: Any = None, session_id: Any = None, txn_id: Any = None) -> Any:
        self.calls.append(("query", txn_id))
        # SDK 3.0: one result per statement.
        return [self.read_rows]

    async def commit(self, txn_id: Any, session_id: Any = None) -> None:
        self.calls.append(("commit", txn_id))

    async def cancel(self, txn_id: Any, session_id: Any = None) -> None:
        self.calls.append(("cancel", txn_id))


@pytest.mark.asyncio
async def test_interactive_is_interactive() -> None:
    tx = InteractiveTransaction(_FakeTxnClient(), "TXN")
    assert tx.is_interactive is True


@pytest.mark.asyncio
async def test_interactive_add_passes_txn_id_and_returns_rows() -> None:
    c = _FakeTxnClient()
    tx = InteractiveTransaction(c, "TXN")
    rows = await tx.add("CREATE User:1 CONTENT $data;", {"data": {"name": "x"}})
    assert rows == [{"id": "User:1"}]
    assert ("query_raw", "TXN") in c.calls


@pytest.mark.asyncio
async def test_interactive_add_raises_on_err() -> None:
    c = _FakeTxnClient()
    c.err_envelope = {"result": [{"status": "ERR", "result": "boom"}]}
    tx = InteractiveTransaction(c, "TXN")
    with pytest.raises(SurrealDbError, match="rolled back"):
        await tx.add("CREATE User:1 CONTENT $data;", {"data": {}})


@pytest.mark.asyncio
async def test_interactive_run_read_passes_txn_id() -> None:
    c = _FakeTxnClient()
    tx = InteractiveTransaction(c, "TXN")
    rows = await tx.run_read("SELECT * FROM User;", {})
    assert rows == [{"id": "User:1", "name": "x"}]
    assert ("query", "TXN") in c.calls


@pytest.mark.asyncio
async def test_interactive_commit_and_cancel_use_txn_id() -> None:
    c = _FakeTxnClient()
    await InteractiveTransaction(c, "TXN").commit()
    assert ("commit", "TXN") in c.calls
    c2 = _FakeTxnClient()
    await InteractiveTransaction(c2, "TXN2").cancel()
    assert ("cancel", "TXN2") in c2.calls


def _connect() -> None:
    SurrealDBConnectionManager.set_connection(
        url=f"ws://{os.environ.get('SURREALDB_HOST', 'localhost')}:{os.environ.get('SURREALDB_PORT', '8000')}/rpc",
        user="root",
        password="root",
        namespace="ns",
        database="db",
    )


async def _clear(client) -> None:
    """Empty TxUser, defining it first when it does not exist.

    On SurrealDB 3.x, reading a table that does not exist raises NotFoundError: a test that reads TxUser after a
    rolled-back transaction must not depend on an earlier test having created it. DELETE on such a table raises too,
    hence the suppression.
    """
    with contextlib.suppress(Exception):
        await _client.query(client, "DEFINE TABLE IF NOT EXISTS TxUser;", {})
    with contextlib.suppress(Exception):
        await _client.query(client, "DELETE TxUser;", {})


class TxUser(BaseSurrealModel):
    model_config = SurrealConfigDict(primary_key="id")
    id: str | None = None
    name: str


class TestTransactionE2E:
    @pytest.mark.asyncio
    async def test_empty_transaction_is_noop(self) -> None:
        _connect()
        async with SurrealDBConnectionManager.transaction():
            pass  # nothing buffered → no query sent, no error
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_commit_persists_saves(self) -> None:
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        async with SurrealDBConnectionManager.transaction() as tx:
            await TxUser(id="alice", name="Alice").save(tx=tx)
            await TxUser(id="bob", name="Bob").save(tx=tx)
        rows = await _client.query(client, "SELECT * FROM TxUser;", {})
        assert len(rows) == 2
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_exception_rolls_back_saves(self) -> None:
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        with pytest.raises(RuntimeError):
            async with SurrealDBConnectionManager.transaction() as tx:
                await TxUser(id="carol", name="Carol").save(tx=tx)
                raise RuntimeError("boom")
        rows = await _client.query(client, "SELECT * FROM TxUser;", {})
        assert len(rows) == 0  # nothing persisted
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_failed_transaction_raises_and_rolls_back(self) -> None:
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        # Two creates with the same id inside one tx → second fails → whole tx rolls back.
        with pytest.raises(SurrealDbError, match="rolled back"):
            async with SurrealDBConnectionManager.transaction() as tx:
                await TxUser(id="dup", name="A").save(tx=tx)
                await TxUser(id="dup", name="B").save(tx=tx)
        rows = await _client.query(client, "SELECT * FROM TxUser WHERE id = TxUser:dup;", {})
        assert not rows  # nothing persisted
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_update_in_tx_commits(self) -> None:
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        await TxUser(id="dave", name="Dave").save()

        u = TxUser(id="dave", name="David")
        async with SurrealDBConnectionManager.transaction() as tx:
            await u.update(tx=tx)

        rows = await _client.query(client, "SELECT name FROM TxUser:dave;", {})
        assert rows[0]["name"] == "David"
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_merge_in_tx_commits(self) -> None:
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        await TxUser(id="erin", name="Erin").save()

        erin = TxUser(id="erin", name="Erin")
        async with SurrealDBConnectionManager.transaction() as tx:
            await erin.merge(tx=tx, name="Erin Updated")

        rows = await _client.query(client, "SELECT name FROM TxUser:erin;", {})
        assert rows[0]["name"] == "Erin Updated"
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_delete_in_tx_commits(self) -> None:
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        await TxUser(id="frank", name="Frank").save()

        frank = TxUser(id="frank", name="Frank")
        async with SurrealDBConnectionManager.transaction() as tx:
            await frank.delete(tx=tx)

        rows = await _client.query(client, "SELECT * FROM TxUser:frank;", {})
        assert len(rows) == 0
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_mixed_ops_atomic(self) -> None:
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        await TxUser(id="gina", name="Gina").save()

        with pytest.raises(RuntimeError):
            async with SurrealDBConnectionManager.transaction() as tx:
                await TxUser(id="hank", name="Hank").save(tx=tx)
                await TxUser(id="gina", name="Gina").delete(tx=tx)
                raise RuntimeError("rollback everything")

        rows = await _client.query(client, "SELECT id FROM TxUser;", {})
        ids = {str(r["id"]) for r in rows}
        assert "TxUser:gina" in ids  # delete rolled back
        assert "TxUser:hank" not in ids  # create rolled back
        await SurrealDBConnectionManager.close_connection()


class TestSaveTxAutoId:
    @pytest.mark.asyncio
    async def test_interactive_save_autoid_assigns_id(self) -> None:
        _connect()
        if not await _native_txn_supported():
            await SurrealDBConnectionManager.close_connection()
            pytest.skip("requires SurrealDB 3.x")
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        u = TxUser(name="AutoWS")  # pas d'id
        async with SurrealDBConnectionManager.transaction() as tx:
            await u.save(tx=tx)
        assert u.id is not None
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_http_save_without_id_raises(self) -> None:
        _connect_http()
        with pytest.raises(SurrealDbError, match="explicit id"):
            async with SurrealDBConnectionManager.transaction() as tx:
                await TxUser(name="NoId").save(tx=tx)
        await SurrealDBConnectionManager.close_connection()


@pytest.mark.asyncio
async def test_refresh_tx_works_in_interactive() -> None:
    _connect()
    if not await _native_txn_supported():
        await SurrealDBConnectionManager.close_connection()
        pytest.skip("requires SurrealDB 3.x")
    client = await SurrealDBConnectionManager.get_client()
    await _clear(client)
    await TxUser(id="ref1", name="Before").save()
    await _client.query(client, "UPDATE TxUser:ref1 SET name = 'After';", {})
    u = TxUser(id="ref1", name="Before")
    async with SurrealDBConnectionManager.transaction() as tx:
        await u.refresh(tx=tx)
    assert u.name == "After"
    await SurrealDBConnectionManager.close_connection()


@pytest.mark.asyncio
async def test_refresh_tx_raises_when_buffered() -> None:
    _connect_http()
    u = TxUser(id="x", name="x")
    async with SurrealDBConnectionManager.transaction() as tx:
        with pytest.raises(SurrealDbError, match="3.x"):
            await u.refresh(tx=tx)
    await SurrealDBConnectionManager.close_connection()


@pytest.mark.asyncio
async def test_interactive_read_sees_uncommitted_write() -> None:
    _connect()
    if not await _native_txn_supported():
        await SurrealDBConnectionManager.close_connection()
        pytest.skip("requires SurrealDB 3.x")
    client = await SurrealDBConnectionManager.get_client()
    await _clear(client)
    async with SurrealDBConnectionManager.transaction() as tx:
        await TxUser(id="u1", name="InTx").save(tx=tx)
        found = await TxUser.objects(tx=tx).filter(name="InTx").exec()
        assert len(found) == 1
    await SurrealDBConnectionManager.close_connection()


class TxSignalUser(BaseSurrealModel):
    """Separate model so signal handlers in these tests don't leak into TxUser tests."""

    model_config = SurrealConfigDict(primary_key="id")
    id: str | None = None
    name: str


class TestTransactionSignalsE2E:
    @pytest.mark.asyncio
    async def test_post_save_fires_once_after_successful_commit(self) -> None:
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        with contextlib.suppress(Exception):
            await _client.query(client, "DELETE TxSignalUser;", {})

        seen: list[tuple[str, bool]] = []

        @post_save.connect(TxSignalUser)
        async def _on_save(sender, instance, created) -> None:  # type: ignore[no-untyped-def]
            seen.append((str(instance.id), created))

        try:
            async with SurrealDBConnectionManager.transaction() as tx:
                await TxSignalUser(id="sig1", name="A").save(tx=tx)
                await TxSignalUser(id="sig2", name="B").save(tx=tx)
                # No signals must have fired yet — writes are still buffered.
                assert seen == []
            # Commit succeeded → both post_save fire exactly once, in buffer order.
            # In tx mode the instance keeps the raw id string it was constructed with
            # (no post-commit refresh), hence "sig1"/"sig2" instead of "TxSignalUser:sig1".
            assert seen == [("sig1", True), ("sig2", True)]
        finally:
            post_save.disconnect(_on_save, TxSignalUser)
            await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_post_save_does_not_fire_on_rollback_from_body_exception(self) -> None:
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        with contextlib.suppress(Exception):
            await _client.query(client, "DELETE TxSignalUser;", {})

        seen: list[str] = []

        @post_save.connect(TxSignalUser)
        async def _on_save(sender, instance, created) -> None:  # type: ignore[no-untyped-def]
            seen.append(str(instance.id))

        try:
            with pytest.raises(RuntimeError):
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxSignalUser(id="rb1", name="A").save(tx=tx)
                    raise RuntimeError("boom")
            # Body raised before commit → buffer discarded, no post_save fired.
            assert seen == []
        finally:
            post_save.disconnect(_on_save, TxSignalUser)
            await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_post_save_does_not_fire_on_server_rollback(self) -> None:
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        with contextlib.suppress(Exception):
            await _client.query(client, "DELETE TxSignalUser;", {})

        seen: list[str] = []

        @post_save.connect(TxSignalUser)
        async def _on_save(sender, instance, created) -> None:  # type: ignore[no-untyped-def]
            seen.append(str(instance.id))

        try:
            # Two creates with the same id inside one tx → server rolls back the batch.
            with pytest.raises(SurrealDbError, match="rolled back"):
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxSignalUser(id="dupSig", name="A").save(tx=tx)
                    await TxSignalUser(id="dupSig", name="B").save(tx=tx)
            # Commit failed → no post_save fired (key regression: was firing pre-fix).
            assert seen == []
        finally:
            post_save.disconnect(_on_save, TxSignalUser)
            await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_post_delete_does_not_fire_on_rollback(self) -> None:
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        with contextlib.suppress(Exception):
            await _client.query(client, "DELETE TxSignalUser;", {})
        await TxSignalUser(id="killme", name="X").save()

        seen: list[str] = []

        @post_delete.connect(TxSignalUser)
        async def _on_delete(sender, instance) -> None:  # type: ignore[no-untyped-def]
            seen.append(str(instance.id))

        try:
            with pytest.raises(RuntimeError):
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxSignalUser(id="killme", name="X").delete(tx=tx)
                    raise RuntimeError("rollback")
            assert seen == []
        finally:
            post_delete.disconnect(_on_delete, TxSignalUser)
            await SurrealDBConnectionManager.close_connection()


class TestMergeTxSync:
    @pytest.mark.asyncio
    async def test_merge_in_tx_applies_data_to_instance_at_buffer(self) -> None:
        # The non-tx path calls refresh() to resync; the tx path can't (no reads inside
        # a tx + buffered write), so it applies the merged fields to self at buffer time.
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        await TxUser(id="sync", name="Old").save()

        u = TxUser(id="sync", name="Old")
        async with SurrealDBConnectionManager.transaction() as tx:
            await u.merge(tx=tx, name="NewName")
            # Instance reflects the buffered merge immediately.
            assert u.name == "NewName"
        # After commit, instance and DB agree.
        assert u.name == "NewName"
        rows = await _client.query(client, "SELECT name FROM TxUser:sync;", {})
        assert rows[0]["name"] == "NewName"
        await SurrealDBConnectionManager.close_connection()


def _connect_http() -> None:
    SurrealDBConnectionManager.set_connection(
        url=f"http://{os.environ.get('SURREALDB_HOST', 'localhost')}:{os.environ.get('SURREALDB_PORT', '8000')}",
        user="root",
        password="root",
        namespace="ns",
        database="db",
    )


class TestTransactionDispatchE2E:
    @pytest.mark.asyncio
    async def test_ws_interactive_when_supported(self) -> None:
        _connect()  # ws://
        if not await _native_txn_supported():
            await SurrealDBConnectionManager.close_connection()
            pytest.skip("requires SurrealDB 3.x")
        async with SurrealDBConnectionManager.transaction() as tx:
            assert tx.is_interactive is True
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_http_uses_buffered_and_commits(self) -> None:
        _connect_http()
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        async with SurrealDBConnectionManager.transaction() as tx:
            assert tx.is_interactive is False
            await TxUser(id="http1", name="H").save(tx=tx)
        rows = await _client.query(client, "SELECT * FROM TxUser;", {})
        assert len(rows) == 1
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_interactive_commit_and_rollback(self) -> None:
        _connect()
        if not await _native_txn_supported():
            await SurrealDBConnectionManager.close_connection()
            pytest.skip("requires SurrealDB 3.x")
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        async with SurrealDBConnectionManager.transaction() as tx:
            await TxUser(id="w1", name="W").save(tx=tx)
        assert len(await _client.query(client, "SELECT * FROM TxUser;", {})) == 1
        await _clear(client)
        with pytest.raises(RuntimeError):
            async with SurrealDBConnectionManager.transaction() as tx:
                await TxUser(id="w2", name="W2").save(tx=tx)
                raise RuntimeError("boom")
        assert len(await _client.query(client, "SELECT * FROM TxUser;", {})) == 0
        await SurrealDBConnectionManager.close_connection()


async def _native_txn_supported() -> bool:
    """True if the configured connection runs native interactive transactions: a WebSocket URL and a server with
    ``Features.TRANSACTIONS`` (SurrealDB 3.x and 4.x; never 2.x, whose ``begin()`` SDK 3.0 refuses before sending)."""
    client = await SurrealDBConnectionManager.get_client()
    url = SurrealDBConnectionManager.get_connection_string() or ""
    return url.startswith(("ws://", "wss://")) and bool(client.is_feature_supported(Features.TRANSACTIONS))


class _ProbedClient:
    """A WebSocket client double for ``transaction()``'s strategy probe."""

    def __init__(self, *, supported: bool, begin_error: BaseException | None = None) -> None:
        self.supported = supported
        self.begin_error = begin_error
        self.begun = 0

    def is_feature_supported(self, feature: Any) -> bool:
        assert feature is Features.TRANSACTIONS
        return self.supported

    async def begin(self) -> str:
        self.begun += 1
        if self.begin_error is not None:
            raise self.begin_error
        return "TXN"

    async def commit(self, txn_id: Any) -> None:
        pass

    async def cancel(self, txn_id: Any) -> None:
        pass


class TestTransactionStrategyProbeUnit:
    """AC-8: ``transaction()`` picks the strategy from ``Features.TRANSACTIONS``; nothing leaks from the probe."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("client", "interactive", "begun"),
        [
            (_ProbedClient(supported=True), True, 1),
            (_ProbedClient(supported=False), False, 0),
            (_ProbedClient(supported=True, begin_error=UnsupportedFeatureError("transactions need 3.0.0")), False, 1),
        ],
        ids=["supported", "2.x", "begin-refused"],
    )
    async def test_the_strategy_follows_the_capability(
        self, monkeypatch: pytest.MonkeyPatch, client: _ProbedClient, interactive: bool, begun: int
    ) -> None:
        _connect()

        async def _get_client(cls: Any, name: str | None = None) -> _ProbedClient:
            return client

        monkeypatch.setattr(SurrealDBConnectionManager, "get_client", classmethod(_get_client))

        async with SurrealDBConnectionManager.transaction() as tx:
            assert tx.is_interactive is interactive
            assert isinstance(tx, InteractiveTransaction if interactive else BufferedTransaction)
        assert client.begun == begun


class TestTransactionStrategyE2E:
    @pytest.mark.asyncio
    async def test_a_websocket_transaction_follows_the_server_line(self) -> None:
        """AC-8: interactive on 3.x/4.x, buffered on 2.x — without any exception reaching the block."""
        _connect()
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        async with SurrealDBConnectionManager.transaction() as tx:
            assert tx.is_interactive is client.is_feature_supported(Features.TRANSACTIONS)
            await TxUser(id="probe", name="P").save(tx=tx)
        assert [row["name"] for row in await _client.query(client, "SELECT name FROM TxUser;", {})] == ["P"]
        await SurrealDBConnectionManager.close_connection()


class TestQuerySetTxE2E:
    @pytest.mark.asyncio
    async def test_interactive_bulk_update_in_tx_commits(self) -> None:
        _connect()
        if not await _native_txn_supported():
            await SurrealDBConnectionManager.close_connection()
            pytest.skip("requires SurrealDB 3.x")
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        await TxUser(id="a", name="guest").save()
        await TxUser(id="b", name="guest").save()
        async with SurrealDBConnectionManager.transaction() as tx:
            n = await TxUser.objects(tx=tx).filter(name="guest").bulk_update(name="member")
            assert n == 2
        rows = await _client.query(client, "SELECT name FROM TxUser;", {})
        assert all(r["name"] == "member" for r in rows)
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_interactive_bulk_delete_rolls_back(self) -> None:
        _connect()
        if not await _native_txn_supported():
            await SurrealDBConnectionManager.close_connection()
            pytest.skip("requires SurrealDB 3.x")
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        await TxUser(id="d1", name="x").save()
        with pytest.raises(RuntimeError):
            async with SurrealDBConnectionManager.transaction() as tx:
                await TxUser.objects(tx=tx).filter(name="x").bulk_delete()
                raise RuntimeError("rollback")
        assert len(await _client.query(client, "SELECT * FROM TxUser;", {})) == 1
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_http_bulk_update_in_tx_commits(self) -> None:
        _connect_http()
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        await TxUser(id="h1", name="guest").save()
        async with SurrealDBConnectionManager.transaction() as tx:
            await TxUser.objects(tx=tx).filter(name="guest").bulk_update(name="member")
        rows = await _client.query(client, "SELECT name FROM TxUser;", {})
        assert rows[0]["name"] == "member"
        await SurrealDBConnectionManager.close_connection()

    @pytest.mark.asyncio
    async def test_http_read_in_tx_raises(self) -> None:
        _connect_http()
        client = await SurrealDBConnectionManager.get_client()
        await _clear(client)
        async with SurrealDBConnectionManager.transaction() as tx:
            with pytest.raises(SurrealDbError, match="3.x"):
                await TxUser.objects(tx=tx).filter(name="x").exec()
        await SurrealDBConnectionManager.close_connection()


class TestNativeTxSpikeE2E:
    """Valide l'API de transaction NATIVE du SDK officiel sur le serveur courant.

    Sur SurrealDB 3.x : begin()/txn_id/commit/cancel fonctionnent, les lectures avec
    txn_id voient les écritures non-committées, et l'isolation est réelle. Sur 2.6.x,
    begin() lève NotFoundError → le test est skippé (le fallback buffering est testé
    ailleurs)."""

    @pytest.mark.asyncio
    async def test_native_interactive_transaction(self) -> None:
        from surreal_orm_lite._sdk import NotFoundError

        _connect()  # ws://
        client = await SurrealDBConnectionManager.get_client()
        if not await _native_txn_supported():
            await SurrealDBConnectionManager.close_connection()
            pytest.skip("native interactive transactions require SurrealDB 3.x")

        with contextlib.suppress(Exception):
            await _client.query(client, "DELETE TxSpike;", {})

        async def _select_outside() -> list:
            # SurrealDB 3.x raises NotFoundError for a SELECT on a never-materialized
            # table; the isolation contract treats that as "0 rows visible".
            try:
                return await _client.query(client, "SELECT * FROM TxSpike;", {})
            except NotFoundError:
                return []

        txn = await client.begin()
        await _client.query(client, "CREATE TxSpike:s1 CONTENT { name: 'x' };", {}, txn_id=txn)
        inside = await _client.query(client, "SELECT * FROM TxSpike;", {}, txn_id=txn)
        outside = await _select_outside()
        assert len(inside) == 1  # voit l'écriture non-committée
        assert len(outside) == 0  # isolation : invisible hors txn
        await client.cancel(txn)
        after = await _select_outside()
        assert len(after) == 0  # rollback effectif

        txn2 = await client.begin()
        await _client.query(client, "CREATE TxSpike:s2 CONTENT { name: 'y' };", {}, txn_id=txn2)
        await client.commit(txn2)
        final = await _client.query(client, "SELECT * FROM TxSpike;", {})
        assert len(final) == 1  # commit persiste
        await _client.query(client, "DELETE TxSpike;", {})
        await SurrealDBConnectionManager.close_connection()


# =============================================================================
# Unit tests with fakes — exercise the tx-routed paths in QuerySet / BaseModel
# without requiring a SurrealDB server. These keep patch coverage above 90% on
# CI matrix cells that don't expose those branches naturally.
# =============================================================================


class _FakeTx:
    """Minimal Transaction double honoring the ABC's call-site interface.

    Stores every add()/run_read() call, returns canned values. ``is_interactive``
    is configurable to exercise both strategy branches in model_base / query_set.
    """

    def __init__(self, interactive: bool = True, read_rows: Any = None, add_rows: Any = None) -> None:
        self.interactive = interactive
        self.read_rows = read_rows
        self.add_rows = add_rows
        self.read_calls: list[tuple[str, dict[str, Any]]] = []
        self.add_calls: list[tuple[str, dict[str, Any] | None]] = []
        self.post_commit: list[Any] = []
        self.absorbed: list[BaseException] = []

    @property
    def is_interactive(self) -> bool:
        return self.interactive

    async def run_read(self, sql: str, variables: dict[str, Any] | None = None) -> Any:
        self.read_calls.append((sql, variables or {}))
        if isinstance(self.read_rows, Exception):
            raise self.read_rows
        return self.read_rows

    async def add(self, sql: str, variables: dict[str, Any] | None = None) -> Any:
        self.add_calls.append((sql, variables))
        return self.add_rows

    def enqueue_post_commit(self, cb: Any) -> None:
        self.post_commit.append(cb)

    def _absorb_failure(self, error: BaseException) -> None:
        self.absorbed.append(error)


class TestTxRoutedQuerySetUnits:
    @pytest.mark.asyncio
    async def test_execute_query_tx_run_read_notfound_returns_empty(self) -> None:
        # query_set.py: _execute_query NotFoundError branch on the tx path.
        from surreal_orm_lite._sdk import NotFoundError

        error = NotFoundError("NotFound", "nope")
        tx = _FakeTx(read_rows=error)
        rows = await TxUser.objects(tx=tx)._execute_query("SELECT * FROM TxUser;", {})
        assert rows == []
        assert tx.absorbed == [error]  # read as no rows: not a failed statement (issue #268)

    @pytest.mark.asyncio
    async def test_execute_query_tx_relayed_error_is_not_absorbed(self) -> None:
        from surreal_orm_lite._sdk import ServerError

        tx = _FakeTx(read_rows=ServerError("Internal", "boom"))
        with pytest.raises(ServerError, match="boom"):
            await TxUser.objects(tx=tx)._execute_query("SELECT * FROM TxUser;", {})
        assert tx.absorbed == []  # relayed: the transaction's failure stands (issue #268)

    @pytest.mark.asyncio
    async def test_get_tx_returns_record(self) -> None:
        tx = _FakeTx(read_rows=[{"id": "TxUser:a", "name": "A"}])
        u = await TxUser.objects(tx=tx).get("a")
        assert u.name == "A"
        # The SELECT used the parametrized $rid form, not interpolation.
        assert tx.read_calls[0][0] == "SELECT * FROM $rid;"

    @pytest.mark.asyncio
    async def test_get_tx_empty_rows_raises(self) -> None:
        from surreal_orm_lite.exceptions import SurrealDbNotFoundError

        tx = _FakeTx(read_rows=[])
        with pytest.raises(SurrealDbNotFoundError):
            await TxUser.objects(tx=tx).get("missing")

    @pytest.mark.asyncio
    async def test_get_tx_run_read_notfound_normalized(self) -> None:
        # Review Fix #1: NotFoundError from the SDK is normalized to the ORM type.
        from surreal_orm_lite._sdk import NotFoundError
        from surreal_orm_lite.exceptions import SurrealDbNotFoundError

        error = NotFoundError("NotFound", "missing table")
        tx = _FakeTx(read_rows=error)
        with pytest.raises(SurrealDbNotFoundError):
            await TxUser.objects(tx=tx).get("a")
        assert tx.absorbed == [error]

    @pytest.mark.asyncio
    async def test_all_tx_returns_rows(self) -> None:
        tx = _FakeTx(read_rows=[{"id": "TxUser:a", "name": "A"}, {"id": "TxUser:b", "name": "B"}])
        rows = await TxUser.objects(tx=tx).all()
        assert len(rows) == 2

    @pytest.mark.asyncio
    async def test_all_tx_notfound_returns_empty_list(self) -> None:
        from surreal_orm_lite._sdk import NotFoundError

        error = NotFoundError("NotFound", "table missing")
        tx = _FakeTx(read_rows=error)
        rows = await TxUser.objects(tx=tx).all()
        assert rows == []
        assert tx.absorbed == [error]

    @pytest.mark.asyncio
    async def test_bulk_create_tx_buffered_returns_inputs(self) -> None:
        # Buffered: add() returns None, bulk_create returns the input models unchanged.
        tx = _FakeTx(interactive=False, add_rows=None)
        models = [TxUser(id="x", name="X"), TxUser(id="y", name="Y")]
        out = await TxUser.objects(tx=tx).bulk_create(models)
        assert out is models
        assert tx.add_calls[0][0].startswith("INSERT INTO TxUser")

    @pytest.mark.asyncio
    async def test_bulk_create_tx_interactive_returns_db_rows(self) -> None:
        # Interactive: add() returns rows, bulk_create rehydrates models from them.
        tx = _FakeTx(interactive=True, add_rows=[{"id": "TxUser:a", "name": "A"}])
        out = await TxUser.objects(tx=tx).bulk_create([TxUser(id="a", name="A")])
        assert len(out) == 1
        assert out[0].name == "A"

    @pytest.mark.asyncio
    async def test_bulk_update_tx_buffered_returns_zero(self) -> None:
        # Buffered add() returns None → bulk_update reports 0 (not knowable until commit).
        tx = _FakeTx(interactive=False, add_rows=None)
        n = await TxUser.objects(tx=tx).filter(name="x").bulk_update(name="y")
        assert n == 0

    @pytest.mark.asyncio
    async def test_bulk_delete_tx_buffered_returns_zero(self) -> None:
        tx = _FakeTx(interactive=False, add_rows=None)
        n = await TxUser.objects(tx=tx).filter(name="x").bulk_delete()
        assert n == 0


class TestTxRoutedModelUnits:
    @pytest.mark.asyncio
    async def test_refresh_tx_interactive_no_id_raises(self) -> None:
        u = TxUser(name="NoId")  # no id
        tx = _FakeTx(interactive=True, read_rows=[])
        with pytest.raises(SurrealDbError, match="not recorded yet"):
            await u.refresh(tx=tx)

    @pytest.mark.asyncio
    async def test_refresh_tx_interactive_no_dict_raises(self) -> None:
        # run_read returns no dict-shaped row → "no record found".
        u = TxUser(id="ghost", name="x")
        tx = _FakeTx(interactive=True, read_rows=[])
        with pytest.raises(SurrealDbError, match="no record found"):
            await u.refresh(tx=tx)

    @pytest.mark.asyncio
    async def test_save_tx_interactive_autoid_applies_returned_fields(self) -> None:
        # save(tx=) auto-id on an interactive tx: rows returned by add() are merged into self.
        tx = _FakeTx(interactive=True, add_rows=[{"id": "TxUser:auto", "name": "Auto"}])
        u = TxUser(name="Auto")  # no id → triggers auto-id branch
        await u.save(tx=tx)
        assert u.id == "TxUser:auto"

    @pytest.mark.asyncio
    async def test_update_tx_with_signals_enqueues_post_commit(self) -> None:
        # update() tx + signals branch: pre_update fires inline, post_update is enqueued.
        from surreal_orm_lite.signals import post_update, pre_update

        seen_pre: list[Any] = []
        seen_post: list[Any] = []

        async def on_pre(sender: Any, instance: Any, update_fields: Any) -> None:
            seen_pre.append(update_fields)

        async def on_post(sender: Any, instance: Any, update_fields: Any) -> None:
            seen_post.append(update_fields)

        pre_update.connect(TxUser)(on_pre)
        post_update.connect(TxUser)(on_post)
        try:
            tx = _FakeTx(interactive=False, add_rows=None)
            u = TxUser(id="u1", name="N")
            await u.update(tx=tx)
            assert seen_pre and not seen_post  # pre fired, post deferred
            for cb in tx.post_commit:
                await cb()
            assert seen_post  # post fired after we drained the queue
        finally:
            pre_update.disconnect(on_pre, TxUser)
            post_update.disconnect(on_post, TxUser)

    @pytest.mark.asyncio
    async def test_merge_tx_buffered_with_signals_applies_to_instance(self) -> None:
        # merge(tx=) buffered + signals: pre_update fires, fields applied in-memory, post_update deferred.
        from surreal_orm_lite.signals import post_update, pre_update

        fired_pre: list[Any] = []
        fired_post: list[Any] = []

        async def on_pre(sender: Any, instance: Any, update_fields: Any) -> None:
            fired_pre.append(update_fields)

        async def on_post(sender: Any, instance: Any, update_fields: Any) -> None:
            fired_post.append(update_fields)

        pre_update.connect(TxUser)(on_pre)
        post_update.connect(TxUser)(on_post)
        try:
            tx = _FakeTx(interactive=False, add_rows=None)
            u = TxUser(id="u2", name="Before")
            await u.merge(tx=tx, name="After")
            assert u.name == "After"  # buffered: applied in-memory at buffer time
            assert fired_pre and not fired_post
            for cb in tx.post_commit:
                await cb()
            assert fired_post
        finally:
            pre_update.disconnect(on_pre, TxUser)
            post_update.disconnect(on_post, TxUser)

    @pytest.mark.asyncio
    async def test_objects_tx_attaches_tx_to_queryset(self) -> None:
        tx = _FakeTx()
        qs = TxUser.objects(tx=tx)
        assert qs._tx is tx


# =============================================================================
# Issue #268: after a failed statement, the transaction is cancelled when the block ends and leaving
# the block raises — on every strategy, as buffered transactions already fail as a whole.
# =============================================================================


class _FailingTxnClient(_FakeTxnClient):
    """``_FakeTxnClient`` whose reads raise ``read_error`` and whose writes raise ``write_error`` when set."""

    def __init__(self) -> None:
        super().__init__()
        self.read_error: BaseException | None = None
        self.write_error: BaseException | None = None

    async def query_raw(self, sql: str, params: Any = None, session_id: Any = None, txn_id: Any = None) -> dict[str, Any]:
        if self.write_error is not None:
            self.calls.append(("query_raw", txn_id))
            raise self.write_error
        return await super().query_raw(sql, params, session_id, txn_id)

    async def query(self, sql: str, vars: Any = None, session_id: Any = None, txn_id: Any = None) -> Any:
        if self.read_error is not None:
            self.calls.append(("query", txn_id))
            raise self.read_error
        return await super().query(sql, vars, session_id, txn_id)


class TestInteractiveFailedStatementUnits:
    """The interactive strategy records every statement that fails; ``commit()`` then cancels and raises."""

    @pytest.mark.asyncio
    async def test_commit_after_a_failed_write_cancels_and_raises(self) -> None:
        c = _FailingTxnClient()
        tx = InteractiveTransaction(c, "TXN")
        await tx.add("CREATE User:1 CONTENT $data;", {"data": {}})
        c.err_envelope = {"result": [{"status": "ERR", "result": "boom"}]}
        with pytest.raises(SurrealDbError, match="rolled back: boom") as failed:
            await tx.add("CREATE User:2 CONTENT $data;", {"data": {}})
        with pytest.raises(SurrealDbError, match="nothing was committed") as info:
            await tx.commit()
        assert type(info.value) is SurrealDbError
        assert info.value.__cause__ is failed.value
        assert str(info.value) == f"{_CANCELLED_AFTER_FAILURE} (SurrealDbError)"  # the type name only (#278)
        assert ("commit", "TXN") not in c.calls
        assert c.calls.count(("cancel", "TXN")) == 1

    @pytest.mark.asyncio
    async def test_commit_after_a_request_that_raised_cancels_and_raises(self) -> None:
        c = _FailingTxnClient()
        c.write_error = RuntimeError("socket closed")
        tx = InteractiveTransaction(c, "TXN")
        with pytest.raises(RuntimeError, match="socket closed"):
            await tx.add("CREATE User:1;", {})
        with pytest.raises(SurrealDbError, match="nothing was committed"):
            await tx.commit()
        assert ("commit", "TXN") not in c.calls
        assert ("cancel", "TXN") in c.calls

    @pytest.mark.asyncio
    async def test_commit_after_a_failed_read_cancels_and_raises(self) -> None:
        from surreal_orm_lite._sdk import ServerError

        c = _FailingTxnClient()
        c.read_error = ServerError("Internal", "read refused")
        tx = InteractiveTransaction(c, "TXN")
        await tx.add("CREATE User:1;", {})
        with pytest.raises(ServerError, match="read refused"):
            await tx.run_read("SELECT * FROM User;", {})
        with pytest.raises(SurrealDbError, match="nothing was committed"):
            await tx.commit()
        assert ("commit", "TXN") not in c.calls
        assert ("cancel", "TXN") in c.calls

    @pytest.mark.asyncio
    async def test_a_failure_the_orm_reads_as_an_answer_does_not_fail_the_transaction(self) -> None:
        """A missing table reads as no rows: the ORM absorbs that read's error, and the transaction commits."""
        from surreal_orm_lite._sdk import NotFoundError

        c = _FailingTxnClient()
        c.read_error = NotFoundError("NotFound", "The table 'User' does not exist")
        tx = InteractiveTransaction(c, "TXN")
        with pytest.raises(NotFoundError) as info:
            await tx.run_read("SELECT * FROM User;", {})
        tx._absorb_failure(info.value)
        await tx.commit()
        assert ("commit", "TXN") in c.calls
        assert ("cancel", "TXN") not in c.calls

    @pytest.mark.asyncio
    async def test_a_conflict_raises_a_conflict_at_commit(self) -> None:
        c = _FailingTxnClient()
        c.write_error = RuntimeError(
            "Transaction conflict: Write conflict, retry the transaction. This transaction can be retried"
        )
        tx = InteractiveTransaction(c, "TXN")
        with pytest.raises(SurrealDbConflictError):
            await tx.add("UPDATE counter:c SET n += 1;", {})
        with pytest.raises(SurrealDbConflictError, match="nothing was committed"):
            await tx.commit()
        assert ("commit", "TXN") not in c.calls

    @pytest.mark.asyncio
    async def test_retry_on_conflict_retries_a_transaction_whose_conflict_was_caught(self) -> None:
        from surreal_orm_lite.concurrency import retry_on_conflict

        attempts: list[_FailingTxnClient] = []

        @retry_on_conflict(max_retries=2, base_delay=0.001, jitter=False)
        async def work() -> str:
            c = _FailingTxnClient()
            if not attempts:
                c.write_error = RuntimeError("Transaction conflict: Write conflict. This transaction can be retried")
            attempts.append(c)
            tx = InteractiveTransaction(c, "TXN")
            with contextlib.suppress(SurrealDbConflictError):
                await tx.add("UPDATE counter:c SET n += 1;", {})
            await tx.commit()
            return "done"

        assert await work() == "done"
        assert len(attempts) == 2
        assert ("commit", "TXN") not in attempts[0].calls
        assert ("commit", "TXN") in attempts[1].calls

    @pytest.mark.asyncio
    async def test_cancel_is_sent_once(self) -> None:
        c = _FailingTxnClient()
        tx = InteractiveTransaction(c, "TXN")
        c.err_envelope = {"result": [{"status": "ERR", "result": "boom"}]}
        with pytest.raises(SurrealDbError):
            await tx.add("CREATE User:1;", {})
        with pytest.raises(SurrealDbError, match="nothing was committed"):
            await tx.commit()
        await tx.cancel()  # transaction() cancels again after a failed commit
        assert c.calls.count(("cancel", "TXN")) == 1

    @pytest.mark.asyncio
    async def test_a_transaction_without_failure_commits(self) -> None:
        c = _FailingTxnClient()
        tx = InteractiveTransaction(c, "TXN")
        await tx.add("CREATE User:1;", {})
        await tx.run_read("SELECT * FROM User;", {})
        await tx.commit()
        assert ("commit", "TXN") in c.calls
        assert ("cancel", "TXN") not in c.calls


class _SlowTxnClient(_FakeTxnClient):
    """``_FakeTxnClient`` whose requests never answer."""

    async def query_raw(self, sql: str, params: Any = None, session_id: Any = None, txn_id: Any = None) -> dict[str, Any]:
        self.calls.append(("query_raw", txn_id))
        await asyncio.sleep(10)
        raise AssertionError("unreachable")

    async def query(self, sql: str, vars: Any = None, session_id: Any = None, txn_id: Any = None) -> Any:
        self.calls.append(("query", txn_id))
        await asyncio.sleep(10)


class TestInterruptedStatementUnits:
    """A statement interrupted inside the block (a timeout, a task cancellation) fails the transaction too."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["add", "run_read"])
    async def test_commit_after_an_interrupted_statement_cancels_and_raises(self, path: str) -> None:
        c = _SlowTxnClient()
        tx = InteractiveTransaction(c, "TXN")
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await getattr(tx, path)("SELECT 1;", {})
        with pytest.raises(SurrealDbError, match="nothing was committed"):
            await tx.commit()
        assert ("commit", "TXN") not in c.calls
        assert c.calls.count(("cancel", "TXN")) == 1


class TestFailedStatementReadme:
    """The README's 2.x vs 3.x table says where the v0.30.3 row was measured."""

    def test_server_behaviour_header_sentence(self) -> None:
        """Its exact text, in version order among the other releases' sentences."""
        assert_server_header_sentence(
            "The row added in v0.30.3 was measured on 2.7.0 and 3.3.4, over WebSocket and HTTP, and on the embedded "
            "engine, identical on 3.1.5."
        )


class TxNeverWritten(BaseSurrealModel):
    """A table no test writes: reading a missing table without removing one that other tests use."""

    model_config = SurrealConfigDict(table_name="tx_never_written", primary_key="id")
    id: str | None = None
    name: str


class TxFailRow(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name="tx_fail_row", primary_key="id")
    id: str | None = None
    age: int | str


#: ``age`` must be a non-negative ``int``: ``-1`` fails the field's ASSERT, ``"abc"`` its type.
_TX_FAIL_SCHEMA = "DEFINE TABLE tx_fail_row SCHEMAFULL; DEFINE FIELD age ON tx_fail_row TYPE int ASSERT $value >= 0;"


@contextlib.asynccontextmanager
async def _tx_fail_db(transport: str) -> Any:
    """Connect over *transport* (``ws``/``http``) with ``tx_fail_row`` defined fresh; drop it afterwards."""
    host, port = os.environ.get("SURREALDB_HOST", "localhost"), os.environ.get("SURREALDB_PORT", "8000")
    url = f"ws://{host}:{port}/rpc" if transport == "ws" else f"http://{host}:{port}"
    SurrealDBConnectionManager.set_connection(url=url, user="root", password="root", namespace="ns", database="db")
    client = await SurrealDBConnectionManager.get_client()
    with contextlib.suppress(Exception):
        await _client.query(client, "REMOVE TABLE tx_fail_row;", {})
    await _client.query(client, _TX_FAIL_SCHEMA, {})
    try:
        yield client
    finally:
        with contextlib.suppress(Exception):
            await _client.query(client, "REMOVE TABLE tx_fail_row;", {})
        await SurrealDBConnectionManager.close_connection()


async def _stored_ages(client: Any) -> dict[str, Any]:
    rows = await _client.query(client, "SELECT * FROM tx_fail_row;", {})
    return {str(row["id"].id): row["age"] for row in rows or []}


async def _fail_assert(tx: Transaction) -> None:
    await TxFailRow(id="bad", age=-1).save(tx=tx)


async def _fail_type(tx: Transaction) -> None:
    await TxFailRow(id="bad", age="abc").save(tx=tx)


async def _fail_write_by_filter(tx: Transaction) -> None:
    await TxFailRow.objects(tx=tx).filter(age=1).bulk_update(age="abc")


async def _fail_call_function(tx: Transaction) -> None:
    await SurrealDBConnectionManager.call_function("fn::tx_fail_missing", tx=tx)


_FAILING_STATEMENTS = {
    "field-assert": _fail_assert,
    "type-error": _fail_type,
    "write-by-filter": _fail_write_by_filter,
    "call-function": _fail_call_function,
}


@pytest.mark.parametrize("transport", ["ws", "http"])
class TestFailedStatementFailsTheTransactionE2E:
    """On every strategy — interactive (3.x over WebSocket), buffered (2.x, HTTP) — a statement that fails inside the
    block, its error caught there, makes leaving the block raise, and nothing of the block is committed."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing", sorted(_FAILING_STATEMENTS))
    async def test_a_caught_failure_raises_at_exit_and_commits_nothing(self, transport: str, failing: str) -> None:
        async with _tx_fail_db(transport) as client:
            with pytest.raises(SurrealDbError):
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    with contextlib.suppress(SurrealDbError):
                        await _FAILING_STATEMENTS[failing](tx)
            assert await _stored_ages(client) == {}

    @pytest.mark.asyncio
    async def test_the_block_s_own_exception_wins(self, transport: str) -> None:
        async with _tx_fail_db(transport) as client:
            with pytest.raises(RuntimeError, match="the block's own"):
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    with contextlib.suppress(SurrealDbError):
                        await _fail_assert(tx)
                    raise RuntimeError("the block's own")
            assert await _stored_ages(client) == {}

    @pytest.mark.asyncio
    async def test_a_block_without_failure_commits(self, transport: str) -> None:
        async with _tx_fail_db(transport) as client:
            async with SurrealDBConnectionManager.transaction() as tx:
                await TxFailRow(id="a", age=1).save(tx=tx)
                await TxFailRow(id="b", age=2).save(tx=tx)
            assert await _stored_ages(client) == {"a": 1, "b": 2}

    @pytest.mark.asyncio
    async def test_the_next_transaction_commits(self, transport: str) -> None:
        async with _tx_fail_db(transport) as client:
            with pytest.raises(SurrealDbError):
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    with contextlib.suppress(SurrealDbError):
                        await _fail_type(tx)
            async with SurrealDBConnectionManager.transaction() as tx:
                await TxFailRow(id="next", age=3).save(tx=tx)
            assert await _stored_ages(client) == {"next": 3}


class TestInteractiveFailedStatementE2E:
    """SurrealDB 3.x over WebSocket: the interactive strategy's exit error, and the reads the ORM answers itself."""

    @pytest.mark.asyncio
    async def test_the_exit_error_names_the_failed_statement(self) -> None:
        async with _tx_fail_db("ws") as client:
            if not await _native_txn_supported():
                pytest.skip("requires SurrealDB 3.x")
            with pytest.raises(SurrealDbError, match="nothing was committed") as info:
                async with SurrealDBConnectionManager.transaction() as tx:
                    assert tx.is_interactive
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    with pytest.raises(SurrealDbError, match="rolled back") as failed:
                        await _fail_assert(tx)
            assert info.value.__cause__ is failed.value
            assert await _stored_ages(client) == {}

    @pytest.mark.asyncio
    async def test_explicit_commit_after_a_failure_raises_and_cancels(self) -> None:
        async with _tx_fail_db("ws") as client:
            if not await _native_txn_supported():
                pytest.skip("requires SurrealDB 3.x")
            with pytest.raises(SurrealDbError, match="nothing was committed"):
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    with contextlib.suppress(SurrealDbError):
                        await _fail_type(tx)
                    await tx.commit()
            assert await _stored_ages(client) == {}

    @pytest.mark.asyncio
    async def test_reads_of_a_missing_table_do_not_fail_the_transaction(self) -> None:
        """A table never written reads as no rows (``exec()``, ``all()``, ``count()``) and ``get()`` raises "not
        found": the ORM answers those reads itself, so the block still commits."""
        from surreal_orm_lite.exceptions import SurrealDbNotFoundError

        async with _tx_fail_db("ws") as client:
            if not await _native_txn_supported():
                pytest.skip("requires SurrealDB 3.x")
            with contextlib.suppress(Exception):
                await _client.query(client, "REMOVE TABLE tx_never_written;", {})
            async with SurrealDBConnectionManager.transaction() as tx:
                assert await TxNeverWritten.objects(tx=tx).filter(name="x").exec() == []
                assert await TxNeverWritten.objects(tx=tx).all() == []
                assert await TxNeverWritten.objects(tx=tx).count() == 0
                with pytest.raises(SurrealDbNotFoundError):
                    await TxNeverWritten.objects(tx=tx).get("nobody")
                await TxFailRow(id="ok", age=1).save(tx=tx)
            assert await _stored_ages(client) == {"ok": 1}


# =============================================================================
# Issue #278: the errors the ORM raises when a transaction fails give the server's reason and the failed statement's
# position, without the server's excerpt of the statement; the embedded engine's commit error is a SurrealDbError too.
# =============================================================================

#: A literal the tests below put in a statement the server cannot parse: no error the ORM raises may show it.
_LITERAL = "tx-literal-5f1e9a"
#: A statement no SurrealDB line can parse (``SELEC``), holding ``_LITERAL``. The server reports it at column 7.
_UNPARSABLE = f"SELEC '{_LITERAL}' FRM tx_fail_row;"
#: A statement no SurrealDB line can parse, whose literal holds a retryable conflict's words.
_CONFLICT_WORDS = "SELEC 'write conflict' FRM tx_fail_row;"


def _shown(exc: BaseException, text: str) -> list[str]:
    """Where *exc* shows *text*: its ``str()``, its ``repr()`` and its formatted traceback (chained errors included)."""
    shown = {"str": str(exc), "repr": repr(exc), "traceback": "".join(traceback.format_exception(exc))}
    return [where for where, value in shown.items() if text in value]


def _parse_error(position: str, line: str) -> str:
    """A SurrealDB 3.x parse error at *position*, quoting *line* of the query (the shape measured on 3.3.4)."""
    return f"Parse error: Unexpected token `a strand`, expected Eof\n --> [{position}]\n  |\n{line}\n  |       ^^^^^\n"


class TestRaiseForStatusStatementTextUnits:
    """``raise_for_status()`` builds its error from the server's reason and the position it gives."""

    def test_an_error_envelope_gives_the_reason_and_the_position(self) -> None:
        message = _parse_error("1:7", f"1 | {_UNPARSABLE}")
        with pytest.raises(SurrealDbError) as info:
            Transaction.raise_for_status({"error": {"code": -32000, "message": message}})
        assert type(info.value) is SurrealDbError
        assert str(info.value) == (
            "Transaction failed: the server refused the statement: Parse error: Unexpected token `a strand`, "
            "expected Eof (at line 1, column 7 of the statement)"
        )
        assert _shown(info.value, _LITERAL) == []
        assert info.value.__cause__ is None
        assert info.value.__suppress_context__
        assert str(info.value.__context__) == message  # the server's error stays reachable

    def test_an_error_envelope_without_a_position(self) -> None:
        with pytest.raises(SurrealDbError) as info:
            Transaction.raise_for_status({"error": {"code": -32000, "message": "There was a problem with authentication"}})
        assert str(info.value) == "Transaction failed: the server refused the query: There was a problem with authentication"

    def test_a_retryable_conflict_in_an_error_envelope_is_a_conflict(self) -> None:
        message = "Transaction conflict: Write conflict, retry the transaction. This transaction can be retried"
        with pytest.raises(SurrealDbConflictError, match="can be retried"):
            Transaction.raise_for_status({"error": {"code": -32000, "message": message}})

    @pytest.mark.parametrize("envelope", [True, False], ids=["error-envelope", "statement-error"])
    def test_a_parse_error_quoting_conflict_words_is_not_a_conflict(self, envelope: bool) -> None:
        """The conflict typing reads the server's reason, not its excerpt of the statement."""
        message = _parse_error("1:7", f"1 | {_CONFLICT_WORDS}")
        raw = (
            {"error": {"code": -32000, "message": message}} if envelope else {"result": [{"status": "ERR", "result": message}]}
        )
        with pytest.raises(SurrealDbError) as info:
            Transaction.raise_for_status(raw)
        assert type(info.value) is SurrealDbError
        assert not is_conflict_error(info.value)

    @pytest.mark.parametrize("raw", [{"result": None}, {"error": {"message": None}}, None, [_LITERAL]])
    def test_an_unrecognized_shape_is_not_quoted(self, raw: Any) -> None:
        with pytest.raises(SurrealDbError, match="unrecognized query_raw\\(\\) response shape") as info:
            Transaction.raise_for_status(raw)
        assert _shown(info.value, _LITERAL) == []
        assert _shown(info.value, "result") == []
        assert str(info.value.__context__) == repr(raw)
        assert info.value.__suppress_context__

    def test_a_statement_error_that_quotes_the_query_keeps_its_first_line(self) -> None:
        # A value parsed at run time can be refused with a parse error quoting it (SurrealDB 2.x).
        message = (
            "Parse error: Unexpected token `an identifier`, expected no more tokens\n --> [1:5]\n  |\n"
            f"1 | {_LITERAL} x(\n  |     ^^^ \n"
        )
        raw = {"result": [{"status": "ERR", "result": message}]}
        with pytest.raises(SurrealDbError) as info:
            Transaction.raise_for_status(raw)
        assert str(info.value) == (
            "Transaction failed and rolled back: Parse error: Unexpected token `an identifier`, expected no more tokens"
        )
        assert _shown(info.value, _LITERAL) == []
        assert str(info.value.__context__) == message

    def test_a_statement_error_without_an_excerpt_is_kept_whole(self) -> None:
        raw = {"result": [{"status": "ERR", "result": "Database record `probe:c` already exists"}]}
        with pytest.raises(SurrealDbError) as info:
            Transaction.raise_for_status(raw)
        assert str(info.value) == "Transaction failed and rolled back: Database record `probe:c` already exists"
        assert info.value.__context__ is None


class _EnvelopeClient:
    """A client whose ``query_raw()`` answers with an error envelope carrying *message*, as a server does for a query
    it refuses as a whole."""

    def __init__(self, message: str) -> None:
        self.message = message

    async def query_raw(self, sql: str, params: Any = None) -> dict[str, Any]:
        return {"error": {"code": -32000, "message": self.message}}


#: The reason ``_parse_error()`` gives.
_REASON = "Parse error: Unexpected token `a strand`, expected Eof"


class TestBufferedPositionUnits:
    """A buffered commit names the queued statement a position falls in, and gives the line and column in the text
    the caller queued: the ORM's ``$name`` → ``$t<N>_name`` renaming does not shift the column."""

    @staticmethod
    async def _commit_error(queued: list[tuple[str, dict[str, Any] | None]], message: str) -> str:
        tx = BufferedTransaction(_EnvelopeClient(message))
        for statement, variables in queued:
            await tx.add(statement, variables)
        with pytest.raises(SurrealDbError) as info:
            await tx.commit()
        return str(info.value)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("queued", "position", "expected"),
        [
            ([("CREATE a:1;", None), ("SELEC 'x' FRM t;", None)], "3:7", "statement 2 of 2: {r} (at line 1, column 7"),
            (
                [("CREATE a:1\nSET b = 1;", None), ("RETURN 1;\nSELEC 'x';\nRETURN 2;", None)],
                "5:9",
                "statement 2 of 2: {r} (at line 2, column 9",
            ),
            ([("CREATE t SET a = $v, b = 'x' c;", {"v": 1})], "2:33", "statement 1 of 1: {r} (at line 1, column 30"),
            (
                [("RETURN 0;", None), ("CREATE t SET a = $v,\n  b = $w + $v x;", {"v": 1, "w": 2})],
                "4:21",
                "statement 2 of 2: {r} (at line 2, column 15",
            ),
            ([("CREATE t SET a = $v, b = 'x' c;", {"v": 1})], "2:20", "statement 1 of 1: {r} (at line 1, column 19"),
            ([("CREATE t SET a = $v, b = 'x' c;", {"other": 1})], "2:30", "statement 1 of 1: {r} (at line 1, column 30"),
            ([("RETURN (1 +", None)], "3:8", "the query: {r} (at line 3, column 8 of the query)"),
        ],
        ids=[
            "one-line-statements",
            "multi-line-statements",
            "a-renamed-parameter-before-the-column",
            "renamed-parameters-on-earlier-lines-and-after-the-column",
            "inside-a-renamed-parameter",
            "a-parameter-not-renamed",
            "outside-every-statement",
        ],
    )
    async def test_the_position_names_the_statement_as_queued(
        self, queued: list[tuple[str, dict[str, Any] | None]], position: str, expected: str
    ) -> None:
        message = await self._commit_error(queued, _parse_error(position, "…"))
        assert message.startswith("Transaction failed: the server refused " + expected.format(r=_REASON)), message

    @pytest.mark.asyncio
    async def test_a_position_on_the_commit_line_falls_back_to_one_in_a_statement(self) -> None:
        """An unclosed delimiter in the last statement is reported on the ``COMMIT`` line first, then where it opens."""
        message = (
            "Parse error: Unexpected token `COMMIT` expected delimiter `}`\n --> [4:1]\n  |\n4 | COMMIT TRANSACTION;\n"
            "  | ^^^^^^\n --> [3:8]\n  |\n3 | RETURN { a: 1\n  |        ^ expected this delimiter to close\n"
        )
        error = await self._commit_error([("CREATE a:1;", None), ("RETURN { a: 1", None)], message)
        assert error == (
            "Transaction failed: the server refused statement 2 of 2: Parse error: Unexpected token `COMMIT` expected "
            "delimiter `}` (at line 1, column 8 of the statement)"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("queued", "stop", "opened", "expected"),
        [
            (
                [("RETURN { a: 1", None), ("CREATE a:1;", None)],
                "3:1",
                "2:8",
                "statement 1 of 2: Parse error: Unexpected token `CREATE` expected delimiter `}` (at line 1, column 8 of",
            ),
            (
                [("CREATE a:1;", None), ("RETURN { a: 1 ;", None)],
                "3:15",
                "3:8",
                "statement 2 of 2: Parse error: Unexpected token `CREATE` expected delimiter `}` (at line 1, column 15 of",
            ),
        ],
        ids=["the-delimiter-opens-in-an-earlier-statement", "both-positions-in-one-statement"],
    )
    async def test_an_unclosed_delimiter_names_the_statement_it_opens_in(
        self, queued: list[tuple[str, dict[str, Any] | None]], stop: str, opened: str, expected: str
    ) -> None:
        """The server reports where it stopped, then where the delimiter opens: the statement named is the one the
        delimiter opens in, at the first position the server gives in it (where it stopped, when that is in it too)."""
        message = (
            f"Parse error: Unexpected token `CREATE` expected delimiter `}}`\n --> [{stop}]\n  |\n3 | …\n  | ^\n"
            f" --> [{opened}]\n  |\n2 | …\n  |        ^ expected this delimiter to close\n"
        )
        error = await self._commit_error(queued, message)
        assert error.startswith("Transaction failed: the server refused " + expected), error


class _RaisingClient:
    """A client whose ``query_raw()`` raises *error* (not the embedded engine)."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def query_raw(self, sql: str, params: Any = None) -> dict[str, Any]:
        raise self.error


class TestCancellationErrorTextUnits:
    """The error ``commit()`` raises after a failed statement names only that error's type (issue #278)."""

    @pytest.mark.asyncio
    async def test_the_cancellation_error_names_the_failure_s_type(self) -> None:
        c = _FailingTxnClient()
        c.err_envelope = {"error": {"code": -32000, "message": _parse_error("1:7", f"1 | {_UNPARSABLE}")}}
        tx = InteractiveTransaction(c, "TXN")
        with pytest.raises(SurrealDbError) as failed:
            await tx.add(f"CREATE {_UNPARSABLE}", {})
        with pytest.raises(SurrealDbError) as info:
            await tx.commit()
        assert type(info.value) is SurrealDbError
        assert str(info.value) == f"{_CANCELLED_AFTER_FAILURE} (SurrealDbError)"
        assert info.value.__cause__ is failed.value
        assert _shown(info.value, _LITERAL) == []

    @pytest.mark.asyncio
    async def test_a_conflict_s_cancellation_error_is_a_conflict(self) -> None:
        c = _FailingTxnClient()
        c.write_error = RuntimeError(f"{_LITERAL}: Write conflict. This transaction can be retried")
        tx = InteractiveTransaction(c, "TXN")
        with pytest.raises(SurrealDbConflictError):
            await tx.add("UPDATE counter:c SET n += 1;", {})
        with pytest.raises(SurrealDbConflictError) as info:
            await tx.commit()
        assert str(info.value) == f"{_CANCELLED_AFTER_FAILURE} (SurrealDbConflictError)"
        assert _LITERAL not in str(info.value)

    @pytest.mark.asyncio
    async def test_a_runtime_error_of_a_server_client_is_not_rewritten(self) -> None:
        tx = BufferedTransaction(_RaisingClient(RuntimeError("Event loop is closed")))
        await tx.add("CREATE User:1;", None)
        with pytest.raises(RuntimeError, match="Event loop is closed"):
            await tx.commit()


@pytest.mark.parametrize("transport", ["ws", "http"])
class TestBufferedCommitErrorTextE2E:
    """A buffered commit (SurrealDB 2.x over WebSocket, HTTP on both lines) that the server refuses raises
    ``SurrealDbError`` naming the statement, without its text."""

    @pytest.mark.asyncio
    async def test_the_commit_error_keeps_the_statement_text_out(self, transport: str) -> None:
        async with _tx_fail_db(transport) as client:
            if transport == "ws" and await _native_txn_supported():
                pytest.skip("WebSocket on SurrealDB 3.x runs interactive transactions")
            with pytest.raises(SurrealDbError) as info:
                async with SurrealDBConnectionManager.transaction() as tx:
                    assert not tx.is_interactive
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    await tx.add(_UNPARSABLE)
                    queued = len(tx.statements)
            assert type(info.value) is SurrealDbError
            message = str(info.value)
            assert message.startswith(f"Transaction failed: the server refused statement {queued} of {queued}: ")
            assert "Parse error: " in message
            assert message.endswith("(at line 1, column 7 of the statement)")
            assert _shown(info.value, _LITERAL) == []
            assert info.value.__cause__ is None
            assert _LITERAL in str(info.value.__context__)  # the server's error stays reachable
            assert await _stored_ages(client) == {}

    @pytest.mark.asyncio
    async def test_the_column_is_the_one_in_the_queued_text(self, transport: str) -> None:
        """The ORM renames ``$v`` to ``$t1_v`` before sending: the column given is still the caller's."""
        statement = "CREATE tx_fail_row SET age = $v, note = 'x' oops;"
        async with _tx_fail_db(transport):
            if transport == "ws" and await _native_txn_supported():
                pytest.skip("WebSocket on SurrealDB 3.x runs interactive transactions")
            with pytest.raises(SurrealDbError) as info:
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    await tx.add(statement, {"v": 2})
            column = statement.index("oops") + 1
            assert str(info.value).endswith(f"(at line 1, column {column} of the statement)"), str(info.value)

    @pytest.mark.asyncio
    async def test_an_unclosed_last_statement_is_named(self, transport: str) -> None:
        """The server reports the unclosed delimiter on the ``COMMIT`` line first: the statement is still named."""
        async with _tx_fail_db(transport):
            if transport == "ws" and await _native_txn_supported():
                pytest.skip("WebSocket on SurrealDB 3.x runs interactive transactions")
            with pytest.raises(SurrealDbError) as info:
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    await tx.add("RETURN { a: 1")
                    queued = len(tx.statements)
            message = str(info.value)
            assert message.startswith(f"Transaction failed: the server refused statement {queued} of {queued}: "), message
            assert message.endswith("(at line 1, column 8 of the statement)"), message

    @pytest.mark.asyncio
    async def test_an_unclosed_statement_followed_by_another_is_named(self, transport: str) -> None:
        """The server stops in the next statement, then points back to where the delimiter opens."""
        async with _tx_fail_db(transport):
            if transport == "ws" and await _native_txn_supported():
                pytest.skip("WebSocket on SurrealDB 3.x runs interactive transactions")
            with pytest.raises(SurrealDbError) as info:
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    await tx.add("RETURN { a: 1")
                    unclosed = len(tx.statements)
                    await tx.add("CREATE a:1;")
                    queued = len(tx.statements)
            message = str(info.value)
            assert message.startswith(f"Transaction failed: the server refused statement {unclosed} of {queued}: "), message
            assert message.endswith("(at line 1, column 8 of the statement)"), message

    @pytest.mark.asyncio
    async def test_a_parse_error_quoting_conflict_words_is_not_a_conflict(self, transport: str) -> None:
        async with _tx_fail_db(transport) as client:
            if transport == "ws" and await _native_txn_supported():
                pytest.skip("WebSocket on SurrealDB 3.x runs interactive transactions")
            with pytest.raises(SurrealDbError) as info:
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    await tx.add(_CONFLICT_WORDS)
            assert type(info.value) is SurrealDbError
            assert not is_conflict_error(info.value)
            assert await _stored_ages(client) == {}


class TestInteractiveErrorTextE2E:
    """SurrealDB 3.x over WebSocket: a statement the server cannot parse fails inside the block, the block catches its
    error; neither that error nor the cancellation error shows the statement's text."""

    @pytest.mark.asyncio
    async def test_the_exit_error_keeps_the_statement_text_out(self) -> None:
        async with _tx_fail_db("ws") as client:
            if not await _native_txn_supported():
                pytest.skip("requires SurrealDB 3.x")
            with pytest.raises(SurrealDbError) as info:
                async with SurrealDBConnectionManager.transaction() as tx:
                    assert tx.is_interactive
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    with pytest.raises(SurrealDbError) as failed:
                        await tx.add(_UNPARSABLE)
            assert type(info.value) is SurrealDbError
            assert str(info.value) == f"{_CANCELLED_AFTER_FAILURE} (SurrealDbError)"
            assert info.value.__cause__ is failed.value
            assert str(failed.value) == (
                "Transaction failed: the server refused the statement: Parse error: Unexpected token `a strand`, "
                "expected Eof (at line 1, column 7 of the statement)"
            )
            assert _shown(info.value, _LITERAL) == []
            assert _shown(failed.value, _LITERAL) == []
            assert _LITERAL in str(failed.value.__context__)  # the server's error stays reachable
            assert await _stored_ages(client) == {}

    @pytest.mark.asyncio
    async def test_an_explicit_commit_s_error_keeps_the_statement_text_out(self) -> None:
        async with _tx_fail_db("ws") as client:
            if not await _native_txn_supported():
                pytest.skip("requires SurrealDB 3.x")
            with pytest.raises(SurrealDbError) as info:
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    with pytest.raises(SurrealDbError) as failed:
                        await tx.add(_UNPARSABLE)
                    await tx.commit()
            assert str(info.value) == f"{_CANCELLED_AFTER_FAILURE} (SurrealDbError)"
            assert info.value.__cause__ is failed.value
            assert _shown(info.value, _LITERAL) == []
            assert await _stored_ages(client) == {}

    @pytest.mark.asyncio
    async def test_a_parse_error_quoting_conflict_words_is_not_a_conflict(self) -> None:
        async with _tx_fail_db("ws") as client:
            if not await _native_txn_supported():
                pytest.skip("requires SurrealDB 3.x")
            with pytest.raises(SurrealDbError) as info:
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    with pytest.raises(SurrealDbError) as failed:
                        await tx.add(_CONFLICT_WORDS)
            assert type(failed.value) is SurrealDbError
            assert type(info.value) is SurrealDbError
            assert str(info.value) == f"{_CANCELLED_AFTER_FAILURE} (SurrealDbError)"
            assert not is_conflict_error(info.value)
            assert await _stored_ages(client) == {}


def _require_embedded_engine() -> None:
    """Skip when the installed SDK has no in-process engine."""
    from tests.test_embedded import _embedded_engine_available

    if not _embedded_engine_available():
        pytest.skip("the installed surrealdb SDK has no embedded engine")


@contextlib.asynccontextmanager
async def _embedded_tx_db() -> Any:
    """The embedded engine (``mem://``) with ``tx_fail_row`` defined; unset afterwards."""
    _require_embedded_engine()
    SurrealDBConnectionManager.set_connection(url="mem://", namespace="t", database="t")
    try:
        client = await SurrealDBConnectionManager.get_client()
        await _client.query(client, _TX_FAIL_SCHEMA, {})
        yield client
    finally:
        await SurrealDBConnectionManager.unset_connection()


class TestEmbeddedCommitErrorE2E:
    """The commit of a query the embedded engine cannot parse raises ``SurrealDbError`` (``SurrealDbConflictError`` for
    a retryable conflict), as on a server. Its 4.0 core (SDK 3.0) answers such a query with the server's envelope, the
    engine's message kept in ``__context__``; a bare ``RuntimeError`` from the engine is mapped the same way."""

    @pytest.mark.asyncio
    async def test_the_commit_error_is_a_surreal_db_error_without_the_statement_text(self) -> None:
        async with _embedded_tx_db() as client:
            with pytest.raises(SurrealDbError) as info:
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxFailRow(id="ok", age=1).save(tx=tx)
                    await tx.add(_UNPARSABLE)
                    queued = len(tx.statements)
            assert type(info.value) is SurrealDbError
            message = str(info.value)
            assert message.startswith(f"Transaction failed: the server refused statement {queued} of {queued}: ")
            assert message.endswith("(at line 1, column 7 of the statement)")
            assert _shown(info.value, _LITERAL) == []
            assert info.value.__cause__ is None
            assert _LITERAL in str(info.value.__context__)  # the engine's error stays reachable
            assert await _stored_ages(client) == {}

    @pytest.mark.asyncio
    async def test_a_retryable_conflict_is_a_conflict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from surrealdb import AsyncEmbeddedSurrealConnection

        async def conflict(self: Any, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("Failed to commit transaction due to a read or write conflict. This transaction can be retried")

        async with _embedded_tx_db():
            monkeypatch.setattr(AsyncEmbeddedSurrealConnection, "query_raw", conflict)
            with pytest.raises(SurrealDbConflictError, match="can be retried"):
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxFailRow(id="ok", age=1).save(tx=tx)


# --- #320: a write refused for its arguments leaves the transaction as it was --------------------------------------


class TxArgs(BaseSurrealModel):
    """A model whose writes the ORM refuses for their arguments (#320); ``double`` is a computed field."""

    model_config = SurrealConfigDict(table_name="tx_args")

    id: str | None = None
    n: int = 0
    tags: list[str] = []
    double: Computed[int] = computed("n * 2")


class TxArgsEdge(BaseSurrealEdge):
    """An edge, whose ``save()`` refuses ``server_values``/``extra_vars`` (#320)."""

    model_config = SurrealConfigDict(table_name="tx_args_edge")

    quantity: int = 1


def _tx_args_edge() -> TxArgsEdge:
    return TxArgsEdge(in_=RecordID("tx_args", "a"), out=RecordID("tx_args", "b"))


_NO_ID = (SurrealDbError, "^atomic operations require an explicit id")
_ONE = SurrealFunc("1")

#: #320: each write the ORM refuses for one of its arguments, without a request: (test id, the tables the write
#: would note, the call made with the transaction *tx*, the error, its message as a pattern). v0.36.4 and before
#: checked them in the method's body, after the wrapper had noted the tables on the transaction (outside one: put
#: them in flight, dropping their cached reads at the end).
_ARGUMENT_REFUSALS: list[tuple[str, frozenset[str], Callable[[Any], Awaitable[Any]], type[Exception], str]] = [
    # update(), delete(), patch() (issue #320, "Path 2").
    (
        "update-no-id",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(n=1).update(tx=tx),
        SurrealDbError,
        r"^Can't update data, no id found\.$",
    ),
    (
        "delete-no-id",
        frozenset({"tx_args", "<edges>"}),
        lambda tx: TxArgs(n=1).delete(tx=tx),
        SurrealDbError,
        r"^Can't delete data, no id found\.$",
    ),
    (
        "patch-bad-op",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").patch([{"op": "nope", "path": "/n"}], tx=tx),
        ValueError,
        r"^patch operation #0 has invalid op 'nope'",
    ),
    (
        "patch-not-a-list",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").patch([], tx=tx),
        ValueError,
        "^patch operations must be a non-empty list",
    ),
    (
        "patch-computed",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").patch([{"op": "replace", "path": "/double", "value": 4}], tx=tx),
        ValueError,
        r"^patch\(\): double is a computed field",
    ),
    (
        "patch-no-id",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(n=1).patch([{"op": "replace", "path": "/n", "value": 4}], tx=tx),
        SurrealDbError,
        r"^patch\(\) requires an explicit id \(there is nothing to patch without one\)\.$",
    ),
    # An edge's save() (issue #320, "Path 2").
    (
        "edge-save-server_values",
        frozenset({"tx_args_edge"}),
        lambda tx: _tx_args_edge().save(tx=tx, server_values={"quantity": _ONE}),
        SurrealDbError,
        r"^save\(server_values=\) is not available on an edge",
    ),
    (
        "edge-save-extra_vars",
        frozenset({"tx_args_edge"}),
        lambda tx: _tx_args_edge().save(tx=tx, extra_vars={"step": 1}),
        SurrealDbError,
        r"^save\(server_values=\) is not available on an edge",
    ),
    # save() and merge() with server_values/extra_vars, merge() without an id.
    (
        "save-extra_vars-alone",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").save(tx=tx, extra_vars={"step": 1}),
        ValueError,
        "^extra_vars requires server_values",
    ),
    (
        "save-server_values-not-a-function",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").save(tx=tx, server_values={"n": "1"}),
        TypeError,
        r"^server_values\['n'\] must be a SurrealFunc",
    ),
    (
        "save-server_values-computed",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").save(tx=tx, server_values={"double": _ONE}),
        ValueError,
        r"^save\(server_values=\): double is a computed field",
    ),
    (
        "merge-computed",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").merge(tx=tx, double=4),
        ValueError,
        r"^merge\(\): double is a computed field",
    ),
    (
        "merge-extra_vars-alone",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").merge(tx=tx, extra_vars={"step": 1}, n=2),
        ValueError,
        "^extra_vars requires server_values",
    ),
    (
        "merge-server_values-not-a-function",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").merge(tx=tx, server_values={"n": "1"}),
        TypeError,
        r"^server_values\['n'\] must be a SurrealFunc",
    ),
    (
        "merge-server_values-computed",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").merge(tx=tx, server_values={"double": _ONE}),
        ValueError,
        r"^merge\(server_values=\): double is a computed field",
    ),
    (
        "merge-no-id",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(n=1).merge(tx=tx, n=2),
        SurrealDbError,
        r"^No Id for the data to merge: \{'n': 2\}$",
    ),
    (
        "merge-server_values-no-id",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(n=1).merge(tx=tx, server_values={"n": _ONE}, n=2),
        SurrealDbError,
        r"^No Id for the data to merge: \{'n': 2\}$",
    ),
    # The atomic helpers: their field, their amount or values, then the id.
    (
        "atomic_append-field",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").atomic_append("bad field!", "x", tx=tx),
        ValueError,
        "^Invalid atomic field name 'bad field!'",
    ),
    (
        "atomic_increment-computed",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").atomic_increment("double", tx=tx),
        ValueError,
        "^atomic operation: double is a computed field",
    ),
    (
        "atomic_increment-duration",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").atomic_increment("n", timedelta(seconds=1), tx=tx),
        TypeError,
        r"^atomic_increment\(\) adds a number, not a duration",
    ),
    (
        "atomic_append_many-values",
        frozenset({"tx_args"}),
        lambda tx: TxArgs(id="a").atomic_append_many("tags", "x", tx=tx),
        ValueError,
        "^values must be a list of items, got str$",
    ),
    ("atomic_append-no-id", frozenset({"tx_args"}), lambda tx: TxArgs().atomic_append("tags", "x", tx=tx), *_NO_ID),
    ("atomic_remove-no-id", frozenset({"tx_args"}), lambda tx: TxArgs().atomic_remove("tags", "x", tx=tx), *_NO_ID),
    ("atomic_set_add-no-id", frozenset({"tx_args"}), lambda tx: TxArgs().atomic_set_add("tags", "x", tx=tx), *_NO_ID),
    ("atomic_increment-no-id", frozenset({"tx_args"}), lambda tx: TxArgs().atomic_increment("n", tx=tx), *_NO_ID),
    (
        "atomic_append_many-no-id",
        frozenset({"tx_args"}),
        lambda tx: TxArgs().atomic_append_many("tags", ["x"], tx=tx),
        *_NO_ID,
    ),
    (
        "atomic_set_add_many-no-id",
        frozenset({"tx_args"}),
        lambda tx: TxArgs().atomic_set_add_many("tags", ["x"], tx=tx),
        *_NO_ID,
    ),
    (
        "atomic_remove_many-no-id",
        frozenset({"tx_args"}),
        lambda tx: TxArgs().atomic_remove_many("tags", ["x"], tx=tx),
        *_NO_ID,
    ),
    # The QuerySet writes' own argument checks, under objects(tx=).
    (
        "bulk_update-subquery",
        frozenset({"tx_args"}),
        lambda tx: TxArgs.objects(tx=tx).bulk_update(n=Subquery(TxArgs.objects().select("n"))),
        ValueError,
        r"^bulk_update\(\) writes its values as data; 'n' got a subquery",
    ),
    (
        "bulk_update-computed",
        frozenset({"tx_args"}),
        lambda tx: TxArgs.objects(tx=tx).bulk_update(double=4),
        ValueError,
        r"^bulk_update\(\): double is a computed field",
    ),
    (
        "queryset-patch-bad-op",
        frozenset({"tx_args"}),
        lambda tx: TxArgs.objects(tx=tx).patch([{"op": "nope", "path": "/n"}]),
        ValueError,
        r"^patch operation #0 has invalid op 'nope'",
    ),
    (
        "queryset-patch-computed",
        frozenset({"tx_args"}),
        lambda tx: TxArgs.objects(tx=tx).patch([{"op": "replace", "path": "/double", "value": 4}]),
        ValueError,
        r"^patch\(\): double is a computed field",
    ),
]

_ARGUMENT_REFUSAL_IDS = [row[0] for row in _ARGUMENT_REFUSALS]


@pytest.fixture
def no_client(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every ``get_client()`` call from now on, each one failing the call: a refused write asks for no client."""
    requests: list[str] = []

    async def get_client(*args: Any, **kwargs: Any) -> Any:
        requests.append("get_client")
        raise AssertionError("get_client() was called")

    monkeypatch.setattr(SurrealDBConnectionManager, "get_client", get_client)
    return requests


class TestArgumentRefusalLeavesTheTransaction:
    """#320: a write the ORM refuses for one of its arguments — before any request — raises the same error as before
    and leaves its transaction as it was: no statement, no table written with records (``define_indexes(tx=…)``'s
    #304 check reads them), no table for the query cache to drop at the commit. The same on both transaction
    strategies and server lines: this bookkeeping is the client's."""

    @pytest.mark.parametrize(("name", "tables", "write", "error", "pattern"), _ARGUMENT_REFUSALS, ids=_ARGUMENT_REFUSAL_IDS)
    async def test_the_transaction_is_left_as_it_was(
        self,
        no_client: list[str],
        name: str,
        tables: frozenset[str],
        write: Callable[[Any], Awaitable[Any]],
        error: type[Exception],
        pattern: str,
    ) -> None:
        tx = BufferedTransaction(client=None)
        with pytest.raises(error, match=pattern) as raised:
            await write(tx)
        assert type(raised.value) is error
        assert no_client == []
        assert (tx.statements, tx.variables) == ([], {})
        assert tx._records_written() == frozenset()
        assert tx._cache_written() == frozenset()

    async def test_the_transaction_still_takes_a_write(self, no_client: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
        """The refusal does not spoil the transaction: the next write joins it and notes its table. That write, of a
        model with a computed field, reads the server line once per client (#267): a stub client answers it."""
        tx = BufferedTransaction(client=None)
        with pytest.raises(SurrealDbError):
            await TxArgs(n=1).update(tx=tx)
        assert no_client == []

        class Line:
            async def version(self) -> str:
                return "surrealdb-3.3.5"

        line = Line()

        async def get_client(*args: Any, **kwargs: Any) -> Any:
            return line

        monkeypatch.setattr(SurrealDBConnectionManager, "get_client", get_client)
        await TxArgs(id="a", n=1).update(tx=tx)
        assert len(tx.statements) == 1
        assert tx._records_written() == frozenset({"tx_args"})
        assert tx._cache_written() == frozenset({"tx_args"})

    async def test_update_builds_its_payload_before_reading_the_id(self, no_client: list[str]) -> None:
        """``update()`` builds what it writes before it reads the id: a payload that cannot be built raises its own
        error first, as before, also without an id."""

        class Unwritable(TxArgs):
            model_config = SurrealConfigDict(table_name="tx_args")

            @field_serializer("n")
            def _refuse(self, value: int) -> int:
                raise ValueError("n cannot be written")

        with pytest.raises(PydanticSerializationError, match="n cannot be written"):
            await Unwritable(id="a", n=1).update()
        tx = BufferedTransaction(client=None)
        with pytest.raises(PydanticSerializationError, match="n cannot be written"):
            await Unwritable(n=1).update(tx=tx)
        with pytest.raises(SurrealDbError, match="no id found"):
            await TxArgs(n=1).update(tx=tx)
        assert (tx.statements, tx._records_written(), tx._cache_written()) == ([], frozenset(), frozenset())

    async def test_the_merge_checks_keep_their_order(self, no_client: list[str]) -> None:
        """``merge()`` checks its fields, then ``server_values``/``extra_vars``, then the computed server values, then
        the id: each call below has the next refusal too, and raises the earlier one."""
        unsaved = TxArgs(n=1)
        with pytest.raises(ValueError, match=r"^merge\(\): double is a computed field"):
            await unsaved.merge(extra_vars={"step": 1}, double=4)
        with pytest.raises(ValueError, match="^extra_vars requires server_values"):
            await unsaved.merge(extra_vars={"step": 1}, n=2)
        with pytest.raises(ValueError, match=r"^merge\(server_values=\): double is a computed field"):
            await unsaved.merge(server_values={"double": _ONE})
        with pytest.raises(SurrealDbError, match="^No Id for the data to merge"):
            await unsaved.merge(server_values={"n": _ONE})

    async def test_the_atomic_checks_keep_their_order(self, no_client: list[str]) -> None:
        """An atomic helper checks its amount (``atomic_increment()``), then its field, then its values, then the id."""
        unsaved = TxArgs()
        with pytest.raises(TypeError, match="not a duration"):
            await unsaved.atomic_increment("bad field!", timedelta(seconds=1))
        with pytest.raises(ValueError, match="^Invalid atomic field name"):
            await unsaved.atomic_append_many("bad field!", "x")
        with pytest.raises(ValueError, match="^values must be a list"):
            await unsaved.atomic_append_many("tags", "x")
        with pytest.raises(SurrealDbError, match="^atomic operations require"):
            await unsaved.atomic_append_many("tags", ["x"])

    async def test_the_patch_checks_keep_their_order(self, no_client: list[str]) -> None:
        """``patch()`` checks its operations, then the computed fields they write, then the id."""
        unsaved = TxArgs()
        with pytest.raises(ValueError, match="invalid op 'nope'"):
            await unsaved.patch([{"op": "replace", "path": "/double", "value": 1}, {"op": "nope", "path": "/n"}])
        with pytest.raises(ValueError, match="double is a computed field"):
            await unsaved.patch([{"op": "replace", "path": "/double", "value": 1}])
        with pytest.raises(SurrealDbError, match=r"^patch\(\) requires an explicit id"):
            await unsaved.patch([{"op": "replace", "path": "/n", "value": 1}])


# --- #325: a write refused in its body leaves the transaction as it was --------------------------------------------


class TxBody(BaseSurrealModel):
    """A model whose writes the ORM refuses in their body, once the ``invalidates()`` hooks let them through (#325):
    ``wait`` takes a duration and ``tags`` any value, so that a value the ORM cannot send reaches the write."""

    model_config = SurrealConfigDict(table_name="tx_body")

    id: str | None = None
    n: int = 0
    tags: list[Any] = []
    wait: timedelta | None = None


class TxBodyUnwritable(TxBody):
    """``TxBody`` whose ``n`` cannot be serialized: its ``field_serializer`` raises (#325)."""

    model_config = SurrealConfigDict(table_name="tx_body")

    @field_serializer("n")
    def _refuse(self, value: int) -> int:
        raise ValueError("n cannot be written")


class TxBodyEdge(BaseSurrealEdge):
    """An edge between two ``TxBody`` records, with a field of any value (#325)."""

    model_config = SurrealConfigDict(table_name="tx_body_edge")

    w: Any = None


def _tx_body_edge(**fields: Any) -> TxBodyEdge:
    return TxBodyEdge(in_=RecordID("tx_body", "a"), out=RecordID("tx_body", "b"), **fields)


_A, _B = TxBody(id="a"), TxBody(id="b")
_NEGATIVE = timedelta(seconds=-1)
_TOO_BIG = 2**70
_UNSENDABLE_DURATION = (ValueError, r"^Cannot send a negative duration")
_UNSENDABLE_INT = (ValueError, r"^Cannot send 1180591620717411303424: SurrealDB integers are signed 64-bit")
_UNSAVED = (SurrealDbError, r"^Cannot use relations on an unsaved model \(no id\)\.$")
_EDGE_NAME = (ValueError, "^Invalid edge name 'bad edge!'")
_FILTER_NAME = (ValueError, "^Invalid filter field name 'bad field'")
_FOREIGN_EDGE_ID = (ValueError, "^TxBodyEdge: id other:x belongs to table 'other', not to the edge table 'tx_body_edge'$")
_UNSERIALIZABLE = (PydanticSerializationError, "n cannot be written")
_BODY = frozenset({"tx_body"})
_BODY_EDGE = frozenset({"tx_body_edge"})

#: #325: each write the ORM refuses in its body — after its ``invalidates()`` hooks, before any statement is queued or
#: sent: (test id, the tables the write notes, ``None`` for every table, the call made with the transaction *tx*, the
#: error, its message as a pattern). v0.37.5 and before left those tables noted on the transaction (outside one: put
#: them in flight and dropped their cached reads at the end), although nothing was queued or sent.
_BODY_REFUSALS: list[tuple[str, frozenset[str] | None, Callable[[Any], Awaitable[Any]], type[Exception], str]] = [
    # The id checks that run after pre_save.
    (
        "upsert-no-id",
        _BODY,
        lambda tx: TxBody(n=1).upsert(tx=tx),
        SurrealDbError,
        r"^upsert\(\) requires an explicit id \(there is nothing to match without one\)",
    ),
    (
        "save-no-id-buffered",
        _BODY,
        lambda tx: TxBody(n=1).save(tx=tx),
        SurrealDbError,
        r"^save\(tx=\.\.\.\) requires an explicit id on a buffered transaction",
    ),
    # A field name or an extra_vars key refused while the SET statement is compiled.
    (
        "save-server_values-name",
        _BODY,
        lambda tx: TxBody(id="a").save(tx=tx, server_values={"bad field": _ONE}),
        ValueError,
        "^Invalid alias name 'bad field'",
    ),
    (
        "save-extra_vars-binding",
        _BODY,
        lambda tx: TxBody(id="a").save(tx=tx, server_values={"n": _ONE}, extra_vars={"rid": 1}),
        ValueError,
        r"^extra_vars keys collide with internal query bindings: \['rid'\]",
    ),
    (
        "merge-server_values-name",
        _BODY,
        lambda tx: TxBody(id="a").merge(tx=tx, server_values={"bad field": _ONE}),
        ValueError,
        "^Invalid alias name 'bad field'",
    ),
    (
        "merge-extra_vars-binding",
        _BODY,
        lambda tx: TxBody(id="a").merge(tx=tx, server_values={"n": _ONE}, extra_vars={"rid": 1}),
        ValueError,
        r"^extra_vars keys collide with internal query bindings: \['rid'\]",
    ),
    # The relation helpers' own checks; an invalid edge name, or no edge, resolves to every table.
    ("relate-edge-name", None, lambda tx: _A.relate("bad edge!", _B, tx=tx), *_EDGE_NAME),
    ("relate-unsaved-source", _BODY_EDGE, lambda tx: TxBody(n=1).relate("tx_body_edge", _B, tx=tx), *_UNSAVED),
    ("relate-unsaved-target", _BODY_EDGE, lambda tx: _A.relate("tx_body_edge", TxBody(n=1), tx=tx), *_UNSAVED),
    (
        "relate-field-twice",
        _BODY_EDGE,
        lambda tx: _A.relate("tx_body_edge", _B, tx=tx, data={"w": 1}, w=2),
        TypeError,
        r"^relate\(\) got edge field\(s\) \['w'\] both in data= and as keyword arguments",
    ),
    (
        "relate-field-name",
        _BODY_EDGE,
        lambda tx: _A.relate("tx_body_edge", _B, tx=tx, data={"bad field": 1}),
        ValueError,
        "^Invalid relation data field name 'bad field'",
    ),
    (
        "relate-typed-endpoint",
        _BODY_EDGE,
        lambda tx: _A.relate(TxBodyEdge, _B, tx=tx, data={"in": RecordID("tx_body", "x")}),
        ValueError,
        r"^relate\(\): `in`/`out` are the endpoints of edge `TxBodyEdge`",
    ),
    ("remove_relation-edge-name", None, lambda tx: _A.remove_relation("bad edge!", _B, tx=tx), *_EDGE_NAME),
    (
        "remove_relation-blank-target",
        _BODY_EDGE,
        lambda tx: _A.remove_relation("tx_body_edge", " ", tx=tx),
        ValueError,
        r"^remove_relation\(\) target must not be empty or blank",
    ),
    (
        "remove_relation-unsaved",
        _BODY_EDGE,
        lambda tx: TxBody(n=1).remove_relation("tx_body_edge", _B, tx=tx),
        *_UNSAVED,
    ),
    (
        "remove_all_relations-direction",
        _BODY_EDGE,
        lambda tx: _A.remove_all_relations("tx_body_edge", "sideways", tx=tx),
        ValueError,
        "^direction must be 'out', 'in', or 'both', got 'sideways'$",
    ),
    (
        "remove_all_relations-no-edge",
        None,
        lambda tx: _A.remove_all_relations([], tx=tx),
        ValueError,
        r"^remove_all_relations\(\) needs at least one edge$",
    ),
    (
        "remove_all_relations-unsaved",
        _BODY_EDGE,
        lambda tx: TxBody(n=1).remove_all_relations("tx_body_edge", tx=tx),
        *_UNSAVED,
    ),
    # A field or a filter refused while a QuerySet write is compiled.
    (
        "bulk_update-field-name",
        _BODY,
        lambda tx: TxBody.objects(tx=tx).bulk_update(**{"bad field": 1}),
        ValueError,
        "^Invalid bulk_update field name 'bad field'",
    ),
    (
        "bulk_update-filter",
        _BODY,
        lambda tx: TxBody.objects(tx=tx).filter(**{"bad field": 1}).bulk_update(n=1),
        *_FILTER_NAME,
    ),
    (
        "bulk_delete-filter",
        frozenset({"tx_body", "<edges>"}),
        lambda tx: TxBody.objects(tx=tx).filter(**{"bad field": 1}).bulk_delete(),
        *_FILTER_NAME,
    ),
    (
        "queryset-patch-filter",
        _BODY,
        lambda tx: TxBody.objects(tx=tx).filter(**{"bad field": 1}).patch([{"op": "replace", "path": "/n", "value": 1}]),
        *_FILTER_NAME,
    ),
    # An edge id of another table.
    ("edge-save-id", _BODY_EDGE, lambda tx: _tx_body_edge(id=RecordID("other", "x")).save(tx=tx), *_FOREIGN_EDGE_ID),
    (
        "edge-bulk_create-id",
        _BODY_EDGE,
        lambda tx: TxBodyEdge.objects(tx=tx).bulk_create([_tx_body_edge(id=RecordID("other", "x"))]),
        *_FOREIGN_EDGE_ID,
    ),
    # A payload that cannot be serialized.
    ("serializer-save", _BODY, lambda tx: TxBodyUnwritable(id="a", n=1).save(tx=tx), *_UNSERIALIZABLE),
    ("serializer-update", _BODY, lambda tx: TxBodyUnwritable(id="a", n=1).update(tx=tx), *_UNSERIALIZABLE),
    ("serializer-upsert", _BODY, lambda tx: TxBodyUnwritable(id="a", n=1).upsert(tx=tx), *_UNSERIALIZABLE),
    # A value the ORM cannot send, in any write.
    ("value-save", _BODY, lambda tx: TxBody(id="a", wait=_NEGATIVE).save(tx=tx), *_UNSENDABLE_DURATION),
    ("value-save-int", _BODY, lambda tx: TxBody(id="a", n=_TOO_BIG).save(tx=tx), *_UNSENDABLE_INT),
    ("value-update", _BODY, lambda tx: TxBody(id="a", wait=_NEGATIVE).update(tx=tx), *_UNSENDABLE_DURATION),
    ("value-upsert", _BODY, lambda tx: TxBody(id="a", n=_TOO_BIG).upsert(tx=tx), *_UNSENDABLE_INT),
    (
        "value-bulk_create",
        _BODY,
        lambda tx: TxBody.objects(tx=tx).bulk_create([TxBody(id="a", wait=_NEGATIVE)]),
        *_UNSENDABLE_DURATION,
    ),
    ("value-edge-save", _BODY_EDGE, lambda tx: _tx_body_edge(w=_TOO_BIG).save(tx=tx), *_UNSENDABLE_INT),
    (
        "value-edge-bulk_create",
        _BODY_EDGE,
        lambda tx: TxBodyEdge.objects(tx=tx).bulk_create([_tx_body_edge(w=_NEGATIVE)]),
        *_UNSENDABLE_DURATION,
    ),
    ("value-merge", _BODY, lambda tx: TxBody(id="a").merge(tx=tx, wait=_NEGATIVE), *_UNSENDABLE_DURATION),
    (
        "value-merge-extra_vars",
        _BODY,
        lambda tx: TxBody(id="a").merge(tx=tx, server_values={"n": SurrealFunc("$step")}, extra_vars={"step": _TOO_BIG}),
        *_UNSENDABLE_INT,
    ),
    (
        "value-save-extra_vars",
        _BODY,
        lambda tx: TxBody(id="a").save(tx=tx, server_values={"n": SurrealFunc("$step")}, extra_vars={"step": _NEGATIVE}),
        *_UNSENDABLE_DURATION,
    ),
    (
        "value-patch",
        _BODY,
        lambda tx: TxBody(id="a").patch([{"op": "replace", "path": "/wait", "value": _NEGATIVE}], tx=tx),
        *_UNSENDABLE_DURATION,
    ),
    (
        "value-queryset-patch",
        _BODY,
        lambda tx: TxBody.objects(tx=tx).patch([{"op": "replace", "path": "/n", "value": _TOO_BIG}]),
        *_UNSENDABLE_INT,
    ),
    ("value-atomic_append", _BODY, lambda tx: _A.atomic_append("tags", _NEGATIVE, tx=tx), *_UNSENDABLE_DURATION),
    ("value-atomic_remove", _BODY, lambda tx: _A.atomic_remove("tags", _TOO_BIG, tx=tx), *_UNSENDABLE_INT),
    ("value-atomic_set_add", _BODY, lambda tx: _A.atomic_set_add("tags", _NEGATIVE, tx=tx), *_UNSENDABLE_DURATION),
    ("value-atomic_append_many", _BODY, lambda tx: _A.atomic_append_many("tags", [_TOO_BIG], tx=tx), *_UNSENDABLE_INT),
    (
        "value-atomic_increment",
        _BODY,
        lambda tx: _A.atomic_increment("n", Decimal("1e400"), tx=tx),
        ValueError,
        r"^Cannot send Decimal\('1E\+400'\)",
    ),
    ("value-bulk_update", _BODY, lambda tx: TxBody.objects(tx=tx).bulk_update(wait=_NEGATIVE), *_UNSENDABLE_DURATION),
    (
        "value-bulk_update-filter",
        _BODY,
        lambda tx: TxBody.objects(tx=tx).filter(wait=_NEGATIVE).bulk_update(n=1),
        *_UNSENDABLE_DURATION,
    ),
    (
        "value-bulk_delete-filter",
        frozenset({"tx_body", "<edges>"}),
        lambda tx: TxBody.objects(tx=tx).filter(wait=_NEGATIVE).bulk_delete(),
        *_UNSENDABLE_DURATION,
    ),
    (
        "value-relate-data",
        _BODY_EDGE,
        lambda tx: _A.relate("tx_body_edge", _B, tx=tx, data={"w": _NEGATIVE}),
        *_UNSENDABLE_DURATION,
    ),
    ("value-relate-keyword", _BODY_EDGE, lambda tx: _A.relate("tx_body_edge", _B, tx=tx, w=_TOO_BIG), *_UNSENDABLE_INT),
    # relate(EdgeModel, …) creates the edge through its save(), a write in the write: both are taken back.
    ("value-relate-typed", _BODY_EDGE, lambda tx: _A.relate(TxBodyEdge, _B, tx=tx, w=_TOO_BIG), *_UNSENDABLE_INT),
]

#: The rows of :data:`_BODY_REFUSALS` an interactive transaction does not refuse: it creates a record without an id.
_BUFFERED_ONLY = frozenset({"save-no-id-buffered"})

_BODY_STRATEGIES = ("buffered", "interactive")
_BODY_CASES = [
    pytest.param(strategy, *row, id=f"{strategy}-{row[0]}")
    for strategy in _BODY_STRATEGIES
    for row in _BODY_REFUSALS
    if strategy == "buffered" or row[0] not in _BUFFERED_ONLY
]


class _TxBodyClient:
    """The client of an interactive transaction (#325): records every request; answers each with no row, or with a
    failed statement when told to (``fail``)."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.requests: list[str] = []

    async def query_raw(self, query: str, variables: Any = None, txn_id: Any = None) -> Any:
        self.requests.append(query)
        if self.fail:
            return {"result": [{"status": "ERR", "result": "refused by the server"}]}
        return {"result": [{"status": "OK", "result": []}]}

    async def query(self, query: str, variables: Any = None, txn_id: Any = None) -> Any:
        self.requests.append(query)
        return []


def _body_tx(strategy: str, client: _TxBodyClient | None = None) -> tuple[Transaction, list[str]]:
    """A transaction of *strategy* — buffered without a client, or interactive on a fake *client* — and the list of
    what it queued (buffered) or sent (interactive)."""
    if strategy == "interactive":
        client = client or _TxBodyClient()
        return InteractiveTransaction(client, "txn"), client.requests
    tx = BufferedTransaction(client=None)
    return tx, tx.statements


class TestBodyRefusalLeavesTheTransaction:
    """#325: a write the ORM refuses in its body — an id it needs, a name or a key the statement cannot take, an edge
    id of another table, a payload that cannot be serialized, a value the ORM cannot send — raises the same error as
    before and leaves its transaction as it was: nothing queued or sent, no table written with records
    (``define_indexes(tx=…)``'s #304 check reads them) and none for the query cache to drop at the commit. The same on
    both transaction strategies and server lines: this bookkeeping is the client's."""

    @pytest.mark.parametrize(("strategy", "name", "tables", "write", "error", "pattern"), _BODY_CASES)
    async def test_the_transaction_is_left_as_it_was(
        self,
        no_client: list[str],
        strategy: str,
        name: str,
        tables: frozenset[str] | None,
        write: Callable[[Any], Awaitable[Any]],
        error: type[Exception],
        pattern: str,
    ) -> None:
        tx, sent = _body_tx(strategy)
        with pytest.raises(error, match=pattern) as raised:
            await write(tx)
        assert type(raised.value) is error
        assert no_client == []
        assert sent == []
        assert tx._records_written() == frozenset()
        assert tx._cache_written() == frozenset()
        assert tx._first_failure() is None

    @pytest.mark.parametrize("strategy", _BODY_STRATEGIES)
    async def test_the_tables_noted_before_stay_noted(self, no_client: list[str], strategy: str) -> None:
        """A refusal takes back only what its own call noted: the tables of the writes before it stay noted, every
        table included (a refused edge name noted every table for the time of its call)."""
        tx, sent = _body_tx(strategy)
        await TxBody(id="a", n=1).update(tx=tx)
        await _A.relate("tx_body_edge", _B, tx=tx)
        for write, error in (
            (lambda: TxBody(n=1).upsert(tx=tx), SurrealDbError),
            (lambda: _A.relate("bad edge!", _B, tx=tx), ValueError),
            (lambda: TxBody(id="a", wait=_NEGATIVE).update(tx=tx), ValueError),
            (lambda: _A.remove_all_relations([], tx=tx), ValueError),
        ):
            with pytest.raises(error):
                await write()
        assert len(sent) == 2
        assert tx._records_written() == frozenset({"tx_body", "tx_body_edge"})
        assert tx._cache_written() == frozenset({"tx_body", "tx_body_edge"})

    @pytest.mark.parametrize("strategy", _BODY_STRATEGIES)
    async def test_the_transaction_still_takes_a_write(self, no_client: list[str], strategy: str) -> None:
        tx, sent = _body_tx(strategy)
        with pytest.raises(ValueError):
            await _A.relate("bad edge!", _B, tx=tx)
        await TxBody(id="a", n=1).update(tx=tx)
        assert len(sent) == 1
        assert tx._records_written() == frozenset({"tx_body"})
        assert tx._cache_written() == frozenset({"tx_body"})

    async def test_a_buffered_write_that_raises_after_its_statement_keeps_its_table(
        self, no_client: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A write that raises once its statement is queued counts as written: the statement runs at the commit."""

        def applying(self: Any, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("raised after the statement")

        monkeypatch.setattr(TxBody, "_apply_record", applying)
        tx = BufferedTransaction(client=None)
        with pytest.raises(RuntimeError, match="raised after the statement"):
            await TxBody(id="a", n=1).save(tx=tx)
        assert len(tx.statements) == 1
        assert tx._records_written() == frozenset({"tx_body"})
        assert tx._cache_written() == frozenset({"tx_body"})

    async def test_an_interactive_write_that_raises_after_its_request_keeps_its_table(self, no_client: list[str]) -> None:
        """A write whose request was sent counts as written, also when the server refuses it: what the server applied
        is unknown to the client."""
        client = _TxBodyClient(fail=True)
        tx, sent = _body_tx("interactive", client)
        with pytest.raises(SurrealDbError, match="refused by the server"):
            await TxBody(id="a", n=1).save(tx=tx)
        assert len(sent) == 1
        assert tx._records_written() == frozenset({"tx_body"})
        assert tx._cache_written() == frozenset({"tx_body"})
        assert tx._first_failure() is not None


class TxBodyIndexed(BaseSurrealModel):
    """A model with an index for ``define_indexes(tx=…)`` to define after refused writes (#325)."""

    model_config = SurrealConfigDict(table_name="tx_body_indexed", indexes=[Index("tx_body_indexed_name", "name")])

    id: str | None = None
    name: str = ""
    wait: timedelta | None = None


class TestBodyRefusalInTransactionE2E:
    """#325 on both server lines: writes refused in their body leave the transaction as it was, so
    ``define_indexes(tx=…)`` on the same table defines the index instead of refusing it as if a record had been
    written there (#304), and the commit applies it (at once on SurrealDB 3.x over WebSocket, interactive; at the
    commit on 2.x, buffered)."""

    async def test_define_indexes_follows_refused_writes(self) -> None:
        async with orm_client("tx_body_indexed") as client:
            async with SurrealDBConnectionManager.transaction() as tx:
                with pytest.raises(SurrealDbError, match=r"^upsert\(\) requires an explicit id"):
                    await TxBodyIndexed(name="Ada").upsert(tx=tx)
                with pytest.raises(ValueError, match="^Cannot send a negative duration"):
                    await TxBodyIndexed(id="a", wait=_NEGATIVE).save(tx=tx)
                with pytest.raises(ValueError, match="^Invalid bulk_update field name"):
                    await TxBodyIndexed.objects(tx=tx).bulk_update(**{"bad field": 1})
                with pytest.raises(ValueError, match="^Invalid edge name"):
                    await TxBodyIndexed(id="a").relate("bad edge!", TxBodyIndexed(id="b"), tx=tx)
                written = (tx._records_written(), tx._cache_written())
                applied = await TxBodyIndexed.define_indexes(tx=tx)
            info = await _client.query(client, "INFO FOR TABLE tx_body_indexed;", {})
            rows = await _client.query(client, "SELECT * FROM tx_body_indexed;", {})
        assert written == (frozenset(), frozenset())
        assert applied == TxBodyIndexed.index_ddl()
        assert list(info["indexes"]) == ["tx_body_indexed_name"]
        assert rows == []


# ==================== Interactive transactions across a reconnect (v0.51.0, AC-12) ====================


class _GuardedTxnClient(_FakeTxnClient):
    """A :class:`_FakeTxnClient` carrying the manager's per-client guard state, whose reconnect generation a test
    advances with :meth:`reconnects`. With ``server_error`` set, a query advances the generation first and then
    raises it, as a statement answered by the server once the connection came back."""

    def __init__(self) -> None:
        super().__init__()
        self._orm_guard = _client._Guard(self, sdk_reconnect=True, epoch=0, dropped="dropped", owner=None)
        self.server_error: BaseException | None = None
        self.commit_error: BaseException | None = None

    def reconnects(self) -> None:
        self._orm_guard.on_reconnecting()

    async def query_raw(self, sql: str, params: Any = None, session_id: Any = None, txn_id: Any = None) -> dict[str, Any]:
        if self.server_error is not None:
            self.reconnects()
            self.calls.append(("query_raw", txn_id))
            raise self.server_error
        return await super().query_raw(sql, params, session_id, txn_id)

    async def query(self, sql: str, vars: Any = None, session_id: Any = None, txn_id: Any = None) -> Any:
        if self.server_error is not None:
            self.reconnects()
            self.calls.append(("query", txn_id))
            raise self.server_error
        return await super().query(sql, vars, session_id, txn_id)

    async def commit(self, txn_id: Any, session_id: Any = None) -> None:
        if self.commit_error is not None:
            self.calls.append(("commit", txn_id))
            raise self.commit_error
        await super().commit(txn_id, session_id)


def _assert_dropped(error: BaseException) -> None:
    assert isinstance(error, SurrealDbConnectionError)
    assert str(error) == _DROPPED_DURING_TRANSACTION
    assert error.retryable is True and error.may_have_run is False


class TestTransactionAcrossReconnectUnit:
    """AC-12 on a fake guarded client: once the connection reconnected, every operation of an interactive transaction
    begun before raises the retryable drop error, before anything is sent, and its cancel sends nothing."""

    @pytest.mark.parametrize("operation", ["add", "run_read", "run_read_at", "commit"])
    async def test_an_operation_after_a_reconnect_raises_before_sending(self, operation: str) -> None:
        client = _GuardedTxnClient()
        tx = InteractiveTransaction(client, "TXN")
        client.reconnects()

        with pytest.raises(SurrealDbConnectionError) as caught:
            if operation == "add":
                await tx.add("CREATE User:1;")
            elif operation == "run_read":
                await tx.run_read("SELECT * FROM User;")
            elif operation == "run_read_at":
                await tx.run_read("LET $a = 1; SELECT * FROM User;", index=1)
            else:
                await tx.commit()

        _assert_dropped(caught.value)
        assert client.calls == []

    async def test_the_cancel_of_a_transaction_the_connection_lost_sends_nothing(self) -> None:
        client = _GuardedTxnClient()
        tx = InteractiveTransaction(client, "TXN")
        tx._note_cache_write(["User"])
        client.reconnects()

        await tx.cancel()

        assert client.calls == []
        assert tx._cache_written() == frozenset()

    async def test_a_reconnect_reported_before_a_failed_statement_wins_at_the_commit(self) -> None:
        client = _GuardedTxnClient()
        client.err_envelope = {"result": [{"status": "ERR", "result": "boom"}]}
        tx = InteractiveTransaction(client, "TXN")
        with pytest.raises(SurrealDbError, match="rolled back"):
            await tx.add("CREATE User:1;")
        client.reconnects()

        with pytest.raises(SurrealDbConnectionError) as caught:
            await tx.commit()

        _assert_dropped(caught.value)
        assert [call for call, _ in client.calls] == ["query_raw"]

    async def test_without_a_reconnect_the_transaction_runs_as_before(self) -> None:
        client = _GuardedTxnClient()
        tx = InteractiveTransaction(client, "TXN")

        assert await tx.add("CREATE User:1;") == [{"id": "User:1"}]
        await tx.commit()
        await tx.cancel()

        assert client.calls == [("query_raw", "TXN"), ("commit", "TXN"), ("cancel", "TXN")]

    @pytest.mark.parametrize("operation", ["add", "run_read"])
    async def test_a_statement_the_server_answered_after_a_reconnect_raises_the_drop_error(self, operation: str) -> None:
        """A statement let through once the connection came back meets a server that no longer knows the
        transaction: the same retryable error, chained to the server's answer, recorded as a failure."""
        client = _GuardedTxnClient()
        tx = InteractiveTransaction(client, "TXN")
        client.server_error = _sdk.ServerError("Validation", "Transaction not found")

        with pytest.raises(SurrealDbConnectionError) as caught:
            if operation == "add":
                await tx.add("CREATE User:1;")
            else:
                await tx.run_read("SELECT * FROM User;")

        _assert_dropped(caught.value)
        assert caught.value.__cause__ is client.server_error
        assert tx._first_failure() is caught.value

    async def test_a_server_error_without_a_reconnect_is_the_statement_s_own(self) -> None:
        client = _GuardedTxnClient()
        tx = InteractiveTransaction(client, "TXN")
        error = _sdk.ServerError("Validation", "not a reconnect")

        async def refused(sql: str, vars: Any = None, session_id: Any = None, txn_id: Any = None) -> Any:
            raise error

        client.query = refused  # type: ignore[method-assign]
        with pytest.raises(_sdk.ServerError) as caught:
            await tx.run_read("SELECT * FROM User;")

        assert caught.value is error

    async def test_a_commit_caught_by_a_drop_keeps_its_connection_error_and_sends_no_cancel(self) -> None:
        client = _GuardedTxnClient()
        client.commit_error = _sdk.ConnectionUnavailableError("the connection dropped")
        tx = InteractiveTransaction(client, "TXN")

        with pytest.raises(SurrealDbConnectionError) as caught:
            await tx.commit()
        await tx.cancel()

        assert caught.value.retryable is True
        assert caught.value.__cause__ is client.commit_error
        assert client.calls == [("commit", "TXN")]

    async def test_a_commit_that_timed_out_is_still_cancelled(self) -> None:
        client = _GuardedTxnClient()
        client.commit_error = _sdk.TransportTimeoutError("deadline")
        tx = InteractiveTransaction(client, "TXN")

        with pytest.raises(SurrealDbConnectionError) as caught:
            await tx.commit()
        await tx.cancel()

        assert caught.value.retryable is False
        assert client.calls == [("commit", "TXN"), ("cancel", "TXN")]

    async def test_a_statement_caught_by_a_drop_keeps_the_sdk_error_as_its_cause(self) -> None:
        client = _GuardedTxnClient()
        dropped = _sdk.ConnectionUnavailableError("the connection dropped")

        async def cut(sql: str, params: Any = None, session_id: Any = None, txn_id: Any = None) -> Any:
            raise dropped

        client.query_raw = cut  # type: ignore[method-assign]
        tx = InteractiveTransaction(client, "TXN")
        with pytest.raises(SurrealDbConnectionError) as caught:
            await tx.add("CREATE User:1;")

        assert caught.value.__cause__ is dropped

    async def test_a_client_without_a_guard_has_no_reconnect_to_follow(self) -> None:
        client = _FakeTxnClient()
        tx = InteractiveTransaction(client, "TXN")

        await tx.add("CREATE User:1;")
        await tx.commit()

        assert [call for call, _ in client.calls] == ["query_raw", "commit"]


class TestTransactionRegistrationUnit:
    """An interactive transaction is registered on its client, with the task that opened it, while its block runs
    (the drain of a replaced client waits for it)."""

    @staticmethod
    def _serve(monkeypatch: pytest.MonkeyPatch, client: _ProbedClient) -> None:
        _connect()

        async def _get_client(cls: Any, name: str | None = None) -> _ProbedClient:
            return client

        monkeypatch.setattr(SurrealDBConnectionManager, "get_client", classmethod(_get_client))

    async def test_an_interactive_transaction_is_registered_while_its_block_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _ProbedClient(supported=True)
        self._serve(monkeypatch, client)

        async with SurrealDBConnectionManager.transaction() as tx:
            assert isinstance(tx, InteractiveTransaction)
            assert _client.open_transactions(client) == 1
            assert _client.open_transactions(client, excluding=asyncio.current_task()) == 0

        assert _client.open_transactions(client) == 0

    async def test_a_block_that_raises_unregisters_its_transaction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _ProbedClient(supported=True)
        self._serve(monkeypatch, client)

        with pytest.raises(RuntimeError, match="boom"):
            async with SurrealDBConnectionManager.transaction():
                assert _client.open_transactions(client) == 1
                raise RuntimeError("boom")

        assert _client.open_transactions(client) == 0

    async def test_a_buffered_transaction_is_not_registered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _ProbedClient(supported=False)
        self._serve(monkeypatch, client)

        async with SurrealDBConnectionManager.transaction() as tx:
            assert isinstance(tx, BufferedTransaction)
            assert _client.open_transactions(client) == 0


#: A fast SDK reconnect for the tests that cut the connection.
_FAST = ReconnectPolicy(delay=0.05, max_delay=0.2)
_TX_RECONNECT_TABLE = "tx_reconnect"


class TxReconnect(BaseSurrealModel):
    model_config = SurrealConfigDict(table_name=_TX_RECONNECT_TABLE)
    id: str
    n: int = 0


class _Reconnects:
    """Waits for a guarded client's reconnect, through the guard's internal observer hook."""

    def __init__(self, client: Any) -> None:
        self.reconnecting = asyncio.Event()
        self.reconnected = asyncio.Event()
        client._orm_guard.observers.append(self._on)

    def _on(self, event: str) -> None:
        if event == "reconnecting":
            self.reconnecting.set()
        elif event == "connected" and self.reconnecting.is_set():
            self.reconnected.set()


@contextlib.asynccontextmanager
async def _proxied_server() -> AsyncIterator[tuple[CuttableProxy, Any]]:
    """The default connection, as root, through a proxy, the SDK's reconnect on, :data:`_TX_RECONNECT_TABLE` defined:
    the proxy and this loop's shared client. The table is removed afterwards, through a direct connection."""
    async with CuttableProxy() as proxy:
        SurrealDBConnectionManager.set_connection(
            url=proxy.url(), user="root", password="root", namespace="ns", database="db", reconnect=_FAST
        )
        client = await SurrealDBConnectionManager.get_client()
        try:
            await _client.query(
                client,
                f"REMOVE TABLE IF EXISTS {_TX_RECONNECT_TABLE}; DEFINE TABLE {_TX_RECONNECT_TABLE} SCHEMALESS;",
            )
            yield proxy, client
        finally:
            await SurrealDBConnectionManager.unset_connection()
            proxy.accept()
            async with orm_client(_TX_RECONNECT_TABLE):
                pass
            await SurrealDBConnectionManager.unset_connection()


def _sql_sent(proxy: CuttableProxy, start: int = 0) -> list[str]:
    """The SurrealQL of every query the proxy carried, from its connection *start* on."""
    return [
        str(params[0])
        for connection in proxy.log[start:]
        for method, params in connection.requests
        if method == "query" and isinstance(params, list) and params
    ]


def _methods_sent(proxy: CuttableProxy, start: int) -> list[str]:
    return [method for connection in proxy.log[start:] for method in connection.methods()]


async def _rows(client: Any) -> list[Any]:
    return list(await _client.query(client, f"SELECT VALUE record::id(id) FROM {_TX_RECONNECT_TABLE};") or [])


class TestTransactionReconnectE2E:
    """AC-12: an interactive transaction (SurrealDB 3.x and 4.x over WebSocket) lost with its connection raises a
    retryable error before anything more is sent, and nothing of it is written; a commit caught by the drop may have
    run. A buffered transaction (SurrealDB 2.x) commits on the reconnected connection."""

    async def test_a_statement_after_the_reconnect_raises_before_sending_and_nothing_is_written(self) -> None:
        async with _proxied_server() as (proxy, client):
            if not await _native_txn_supported():
                pytest.skip("native interactive transactions require SurrealDB 3.x or 4.x")
            watch = _Reconnects(client)
            with pytest.raises(SurrealDbConnectionError) as caught:
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxReconnect(id="before", n=1).save(tx=tx)
                    start = proxy.connections
                    proxy.cut()
                    await asyncio.wait_for(watch.reconnected.wait(), 10)
                    await asyncio.wait_for(TxReconnect(id="after", n=2).save(tx=tx), 10)

            _assert_dropped(caught.value)
            assert not [sql for sql in _sql_sent(proxy, start) if "after" in sql]
            assert not {"commit", "cancel"} & set(_methods_sent(proxy, start))
            assert await SurrealDBConnectionManager.get_client() is client
            assert await _rows(client) == []

    async def test_a_statement_made_while_the_connection_is_down_raises_at_once(self) -> None:
        async with _proxied_server() as (proxy, client):
            if not await _native_txn_supported():
                pytest.skip("native interactive transactions require SurrealDB 3.x or 4.x")
            watch = _Reconnects(client)
            with pytest.raises(SurrealDbConnectionError) as at_exit:
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxReconnect(id="before", n=1).save(tx=tx)
                    proxy.refuse()
                    start = proxy.connections
                    proxy.cut()
                    await asyncio.wait_for(watch.reconnecting.wait(), 10)
                    with pytest.raises(SurrealDbConnectionError) as caught:
                        await asyncio.wait_for(tx.run_read(f"SELECT * FROM {_TX_RECONNECT_TABLE};"), 2)
                    _assert_dropped(caught.value)
                    proxy.accept()
                    await asyncio.wait_for(watch.reconnected.wait(), 10)

            # Caught in the block: leaving it commits nothing and raises the same error.
            _assert_dropped(at_exit.value)
            assert not {"commit", "cancel"} & set(_methods_sent(proxy, start))
            assert await _rows(client) == []

    async def test_a_block_that_caught_the_error_raises_it_again_at_its_exit(self) -> None:
        async with _proxied_server() as (proxy, client):
            if not await _native_txn_supported():
                pytest.skip("native interactive transactions require SurrealDB 3.x or 4.x")
            watch = _Reconnects(client)
            with pytest.raises(SurrealDbConnectionError) as caught:
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxReconnect(id="before", n=1).save(tx=tx)
                    start = proxy.connections
                    proxy.cut()
                    await asyncio.wait_for(watch.reconnected.wait(), 10)
                    with pytest.raises(SurrealDbConnectionError):
                        await TxReconnect(id="after", n=2).save(tx=tx)

            _assert_dropped(caught.value)
            assert not {"commit", "cancel"} & set(_methods_sent(proxy, start))
            assert await _rows(client) == []

    async def test_a_commit_caught_by_the_drop_may_have_run(self) -> None:
        async with _proxied_server() as (proxy, client):
            if not await _native_txn_supported():
                pytest.skip("native interactive transactions require SurrealDB 3.x or 4.x")
            watch = _Reconnects(client)
            log = proxy.log[-1]
            feed = log.feed

            def cut_at_commit(data: bytes) -> None:
                # The commit is cut once the client sent it, before the server receives it.
                feed(data)
                if "commit" in log.methods():
                    proxy.cut()

            with pytest.raises(SurrealDbConnectionError) as caught:
                async with SurrealDBConnectionManager.transaction() as tx:
                    await TxReconnect(id="before", n=1).save(tx=tx)
                    start = proxy.connections
                    log.feed = cut_at_commit  # type: ignore[method-assign]

            assert caught.value.retryable is True and caught.value.may_have_run is True
            await asyncio.wait_for(watch.reconnected.wait(), 10)
            assert "cancel" not in _methods_sent(proxy, start)
            assert await SurrealDBConnectionManager.get_client() is client
            assert await _rows(client) == []

    async def test_a_buffered_transaction_commits_on_the_reconnected_connection(self) -> None:
        async with _proxied_server() as (proxy, client):
            if await _native_txn_supported():
                pytest.skip("SurrealDB 2.x: transactions over WebSocket are buffered")
            watch = _Reconnects(client)
            async with SurrealDBConnectionManager.transaction() as tx:
                assert isinstance(tx, BufferedTransaction)
                await TxReconnect(id="before", n=1).save(tx=tx)
                proxy.cut()
                await asyncio.wait_for(watch.reconnected.wait(), 10)
                await TxReconnect(id="after", n=2).save(tx=tx)

            assert await SurrealDBConnectionManager.get_client() is client
            assert sorted(await _rows(client)) == ["after", "before"]
