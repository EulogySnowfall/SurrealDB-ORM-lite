"""Connection resilience (v0.51.0): the reconnect policy and the per-connection resilience settings.

Unit tests (no server): :class:`~surreal_orm_lite.ReconnectPolicy` and its conversion to the SDK's
``ReconnectOptions``, the ``reconnect=``/``renew_access=`` settings of ``set_connection()`` and ``add_connection()``,
:class:`~surreal_orm_lite.ConnectionConfig`'s new fields and the settings epoch every setter bumps; the identity key
of a token (its claims, so a renewal is not an identity change), the identity stamp, the compare-and-set of the stored
session with its ``"auth"`` event, and the single renewal of the stored refresh token across event loops; the
attributes a connection error declares (``retryable``, ``may_have_run``, ``tokens``) and how the frontier sets
``may_have_run`` from what it knows of the request.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import concurrent.futures
import contextlib
import dataclasses
import functools
import gc
import json
import re
import threading
import weakref
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from surrealdb import ReconnectOptions

import surreal_orm_lite
from surreal_orm_lite import (
    BaseSurrealModel,
    ConnectionConfig,
    ReconnectPolicy,
    SurrealDBConnectionManager,
    _client,
    _sdk,
    connection_manager,
    resilience,
)
from surreal_orm_lite.auth import AuthTokens
from surreal_orm_lite.exceptions import SurrealDbAuthenticationError, SurrealDbConnectionError
from surreal_orm_lite.testing import embedded_database
from tests._proxy import CuttableProxy
from tests.conftest import _ws_url, default_connection_class, orm_client
from tests.test_embedded import _embedded_engine_available

#: The prefix of the manager's name-mangled private attributes.
_P = "_SurrealDBConnectionManager__"
#: An address nothing listens on: these tests never open a server client.
_UNREACHABLE = "ws://127.0.0.1:9/rpc"
#: The ORM's field of ReconnectPolicy for each field of the SDK's ReconnectOptions (``enabled`` has none).
_SDK_FIELD = {
    "attempts": "attempts",
    "delay": "retry_delay",
    "max_delay": "retry_delay_max",
    "multiplier": "retry_delay_multiplier",
    "jitter": "retry_delay_jitter",
}


def _sdk_error(**kwargs: Any) -> BaseException:
    """What the SDK's ``ReconnectOptions`` raises for these ORM-named values."""
    try:
        ReconnectOptions(**{_SDK_FIELD[name]: value for name, value in kwargs.items()})
    except (TypeError, ValueError) as exc:
        return exc
    raise AssertionError(f"the SDK accepts {kwargs!r}")


@pytest_asyncio.fixture(loop_scope="function")
async def unset_default() -> AsyncIterator[None]:
    """The default connection unset for the test; its settings, reconnect policy and renewal put back after it."""
    default = default_connection_class()
    saved = default._settings()
    saved_resilience = (vars(default)[_P + "reconnect"], vars(default)[_P + "renew_access"])
    await SurrealDBConnectionManager.unset_connection()
    yield
    await SurrealDBConnectionManager.unset_connection()
    if saved[0] is not None:
        url, user, password, namespace, database = saved
        SurrealDBConnectionManager.set_connection(
            url, user, password, namespace, database, reconnect=saved_resilience[0], renew_access=saved_resilience[1]
        )


class _FakeServerClient:
    """A server client nothing talks to: what the retirement of a connection's clients takes out of the cache."""

    def __init__(self) -> None:
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


class TestReconnectPolicy:
    """The policy is the SDK's ``ReconnectOptions`` under the ORM's names, validated by the SDK at construction."""

    def test_defaults_are_the_sdks(self) -> None:
        policy = ReconnectPolicy()
        assert policy.to_sdk() == ReconnectOptions()
        sdk_defaults = ReconnectOptions()
        for name, sdk_name in _SDK_FIELD.items():
            assert getattr(policy, name) == getattr(sdk_defaults, sdk_name), name

    def test_every_field_reaches_the_sdk(self) -> None:
        policy = ReconnectPolicy(attempts=3, delay=0.05, max_delay=0.2, multiplier=1.5, jitter=0.0)
        assert policy.to_sdk() == ReconnectOptions(
            enabled=True,
            attempts=3,
            retry_delay=0.05,
            retry_delay_max=0.2,
            retry_delay_multiplier=1.5,
            retry_delay_jitter=0.0,
        )

    def test_attempts_none_means_no_limit(self) -> None:
        assert ReconnectPolicy(attempts=None).to_sdk().attempts == -1
        assert ReconnectPolicy(attempts=-1).to_sdk().attempts == -1

    def test_zero_attempts_is_allowed(self) -> None:
        options = ReconnectPolicy(attempts=0).to_sdk()
        assert options.attempts == 0
        assert options.enabled is True

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"attempts": "3"},
            {"attempts": True},
            {"attempts": 2.0},
            {"attempts": -2},
            {"delay": "1"},
            {"delay": False},
            {"delay": -0.1},
            {"max_delay": None},
            {"max_delay": -1},
            {"multiplier": "2"},
            {"multiplier": -2.0},
            {"jitter": 1.5},
            {"jitter": -0.1},
            {"jitter": "0.1"},
        ],
        ids=repr,
    )
    def test_bad_values_raise_the_sdks_error_at_construction(self, kwargs: dict[str, Any]) -> None:
        expected = _sdk_error(**kwargs)
        with pytest.raises(type(expected)) as info:
            ReconnectPolicy(**kwargs)
        assert type(info.value) is type(expected)
        assert str(info.value) == str(expected)

    def test_frozen(self) -> None:
        policy = ReconnectPolicy()
        with pytest.raises(dataclasses.FrozenInstanceError):
            policy.attempts = 1  # type: ignore[misc]

    def test_equality_and_hash_by_value(self) -> None:
        assert ReconnectPolicy(delay=0.05) == ReconnectPolicy(delay=0.05)
        assert ReconnectPolicy(delay=0.05) != ReconnectPolicy(delay=0.1)
        assert hash(ReconnectPolicy(delay=0.05)) == hash(ReconnectPolicy(delay=0.05))

    def test_exported(self) -> None:
        assert surreal_orm_lite.ReconnectPolicy is ReconnectPolicy
        assert "ReconnectPolicy" in surreal_orm_lite.__all__
        assert _sdk.ReconnectOptions is ReconnectOptions
        assert "ReconnectOptions" in _sdk.__all__


class TestConnectionConfigFields:
    """``ConnectionConfig`` gains ``reconnect`` and ``renew_access``, appended with defaults: v0.29.0 code still works."""

    def test_v029_construction_still_works_and_the_new_fields_default_to_true(self) -> None:
        by_position = ConnectionConfig("mem://", None, None, "t", "t")
        by_keyword = ConnectionConfig(url="mem://", user=None, password=None, namespace="t", database="t")
        assert by_position == by_keyword
        assert by_position.reconnect is True
        assert by_position.renew_access is True

    def test_the_new_fields_are_appended(self) -> None:
        fields = dataclasses.fields(ConnectionConfig)
        assert [field.name for field in fields][5:] == ["reconnect", "renew_access"]
        assert [field.default for field in fields][5:] == [True, True]

    def test_the_new_fields_count_for_equality(self) -> None:
        policy = ReconnectPolicy(attempts=None)
        config = ConnectionConfig("ws://db:8000/rpc", "root", "secret", "shop", "main", policy, False)
        assert config.reconnect == policy
        assert config.renew_access is False
        assert config != ConnectionConfig("ws://db:8000/rpc", "root", "secret", "shop", "main")
        assert "secret" not in repr(config)


@pytest.mark.usefixtures("unset_default")
class TestConnectionSettings:
    """``reconnect=``/``renew_access=`` per connection, validated before anything is stored, and the settings epoch."""

    def test_set_connection_defaults(self) -> None:
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "u", "p", "t", "d")
        config = SurrealDBConnectionManager.get_config()
        assert config is not None
        assert config.reconnect is True
        assert config.renew_access is True

    def test_set_connection_stores_them(self) -> None:
        policy = ReconnectPolicy(delay=0.05, max_delay=0.2)
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "u", "p", "t", "d", reconnect=policy, renew_access=False)
        assert SurrealDBConnectionManager.get_config() == ConnectionConfig(_UNREACHABLE, "u", "p", "t", "d", policy, False)
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "u", "p", "t", "d", reconnect=False)
        config = SurrealDBConnectionManager.get_config()
        assert config is not None
        assert config.reconnect is False
        # set_connection() gives every setting it does not name its default again.
        assert config.renew_access is True

    def test_add_connection_stores_them(self) -> None:
        policy = ReconnectPolicy(attempts=None)
        SurrealDBConnectionManager.add_connection(
            "rs_a", url=_UNREACHABLE, user="u", password="p", namespace="t", database="a", reconnect=policy, renew_access=False
        )
        assert SurrealDBConnectionManager.get_config("rs_a") == ConnectionConfig(
            _UNREACHABLE, "u", "p", "t", "a", policy, False
        )
        SurrealDBConnectionManager.add_connection("rs_b", url="mem://", namespace="t", database="b")
        config = SurrealDBConnectionManager.get_config("rs_b")
        assert config is not None
        assert (config.reconnect, config.renew_access) == (True, True)

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"reconnect": "yes"}, r"^reconnect must be True, False or a ReconnectPolicy, not str\.$"),
            ({"reconnect": 1}, r"^reconnect must be True, False or a ReconnectPolicy, not int\.$"),
            ({"reconnect": None}, r"^reconnect must be True, False or a ReconnectPolicy, not NoneType\.$"),
            (
                {"reconnect": ReconnectOptions()},
                r"^reconnect must be True, False or a ReconnectPolicy, not ReconnectOptions\.$",
            ),
            ({"renew_access": 1}, r"^renew_access must be True or False, not int\.$"),
            ({"renew_access": "no"}, r"^renew_access must be True or False, not str\.$"),
        ],
        ids=repr,
    )
    def test_a_bad_type_raises_before_anything_is_stored(self, kwargs: dict[str, Any], message: str) -> None:
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "u", "p", "t", "d", renew_access=False)
        SurrealDBConnectionManager.add_connection("rs_a", url=_UNREACHABLE, user="u", password="p", namespace="t", database="a")
        default = default_connection_class()
        conn = SurrealDBConnectionManager._manager_for("rs_a")
        default_before = (SurrealDBConnectionManager.get_config(), default._settings_epoch())
        conn_before = (SurrealDBConnectionManager.get_config("rs_a"), conn._settings_epoch(), conn._settings_generation())

        with pytest.raises(TypeError, match=message):
            SurrealDBConnectionManager.set_connection("mem://", None, None, "x", "y", **kwargs)
        with pytest.raises(TypeError, match=message):
            SurrealDBConnectionManager.add_connection("rs_a", url="mem://", namespace="x", database="y", **kwargs)
        with pytest.raises(TypeError, match=message):
            SurrealDBConnectionManager.add_connection("rs_new", url="mem://", namespace="x", database="y", **kwargs)

        assert (SurrealDBConnectionManager.get_config(), default._settings_epoch()) == default_before
        assert (
            SurrealDBConnectionManager.get_config("rs_a"),
            conn._settings_epoch(),
            conn._settings_generation(),
        ) == conn_before
        assert "rs_new" not in connection_manager._REGISTRY

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            ({}, {"reconnect": ReconnectPolicy(delay=0.05)}),
            ({"reconnect": ReconnectPolicy(delay=0.05)}, {"reconnect": ReconnectPolicy(delay=0.1)}),
            ({"reconnect": ReconnectPolicy()}, {"reconnect": False}),
            ({}, {"renew_access": False}),
        ],
        ids=repr,
    )
    async def test_re_registering_with_other_resilience_settings_retires_the_clients(
        self, first: dict[str, Any], second: dict[str, Any]
    ) -> None:
        loop = asyncio.get_running_loop()
        settings: dict[str, Any] = {"url": _UNREACHABLE, "user": "u", "password": "p", "namespace": "t", "database": "a"}
        SurrealDBConnectionManager.add_connection("rs_a", **settings, **first)
        conn = SurrealDBConnectionManager._manager_for("rs_a")
        client = _FakeServerClient()
        vars(conn)[_P + "clients"][loop] = client
        generation = conn._settings_generation()

        # The same settings again (an equal policy is the same policy) change nothing.
        SurrealDBConnectionManager.add_connection("rs_a", **settings, **dict(first))
        assert conn._settings_generation() == generation
        assert vars(conn)[_P + "clients"].get(loop) is client

        SurrealDBConnectionManager.add_connection("rs_a", **settings, **second)
        assert SurrealDBConnectionManager._manager_for("rs_a") is conn
        assert conn._settings_generation() == generation + 1
        assert vars(conn)[_P + "clients"].get(loop) is None
        config = SurrealDBConnectionManager.get_config("rs_a")
        assert config is not None
        expected = {"reconnect": True, "renew_access": True, **second}
        assert (config.reconnect, config.renew_access) == (expected["reconnect"], expected["renew_access"])

    async def test_set_connection_keeps_its_tolerance(self) -> None:
        """Another policy through ``set_connection()`` retires nothing and bumps no generation (v0.28.0 tolerance)."""
        loop = asyncio.get_running_loop()
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "u", "p", "t", "d")
        default = default_connection_class()
        client = _FakeServerClient()
        vars(default)[_P + "clients"][loop] = client
        generation = default._settings_generation()
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "u", "p", "t", "d", reconnect=False, renew_access=False)
        assert default._settings_generation() == generation
        assert vars(default)[_P + "clients"].get(loop) is client
        vars(default)[_P + "clients"].pop(loop)

    def test_set_connection_bumps_the_settings_epoch(self) -> None:
        default = default_connection_class()
        epoch = default._settings_epoch()
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "u", "p", "t", "d")
        assert default._settings_epoch() == epoch + 1

    @pytest.mark.parametrize(
        ("setter", "value"),
        [
            ("set_url", "ws://127.0.0.1:10/rpc"),
            ("set_user", "v"),
            ("set_password", "q"),
            ("set_namespace", "n2"),
            ("set_database", "d2"),
        ],
    )
    @pytest.mark.parametrize("valid", [None, True, False], ids=["no-reconnect", "reconnect-valid", "reconnect-invalid"])
    async def test_every_setter_bumps_the_settings_epoch(
        self, monkeypatch: pytest.MonkeyPatch, setter: str, value: str, valid: bool | None
    ) -> None:
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "u", "p", "t", "d")
        default = default_connection_class()
        validations: list[int] = []

        async def validate_connection() -> bool:
            validations.append(default._settings_epoch())
            return bool(valid)

        monkeypatch.setattr(default, "validate_connection", validate_connection)
        epoch = default._settings_epoch()
        if valid is None:
            assert await getattr(SurrealDBConnectionManager, setter)(value) is True
            assert validations == []
        else:
            assert await getattr(SurrealDBConnectionManager, setter)(value, reconnect=True) is valid
            # The validation already runs under the new epoch.
            assert validations == [epoch + 1]
        assert default._settings_epoch() > epoch

    def test_settings_epochs_are_per_connection(self) -> None:
        SurrealDBConnectionManager.add_connection("rs_a", url="mem://", namespace="t", database="a")
        SurrealDBConnectionManager.add_connection("rs_b", url="mem://", namespace="t", database="b")
        a = SurrealDBConnectionManager._manager_for("rs_a")
        b = SurrealDBConnectionManager._manager_for("rs_b")
        before = b._settings_epoch()
        SurrealDBConnectionManager.add_connection("rs_a", url="mem://", namespace="t", database="a2")
        assert b._settings_epoch() == before
        assert a._settings_epoch() > 0

    def test_unset_connection_forgets_them(self) -> None:
        SurrealDBConnectionManager.add_connection(
            "rs_a", url=_UNREACHABLE, user="u", password="p", namespace="t", database="a", reconnect=False, renew_access=False
        )
        conn = SurrealDBConnectionManager._manager_for("rs_a")
        conn._clear_settings()
        assert vars(conn)[_P + "reconnect"] is True
        assert vars(conn)[_P + "renew_access"] is True


@pytest.mark.usefixtures("unset_default")
@pytest.mark.skipif(not _embedded_engine_available(), reason="the installed surrealdb SDK has no embedded engine")
class TestEmbeddedBlockKeepsThem:
    """``embedded_database()`` points the connection at an in-process engine for its block, then puts back the
    connection's reconnect policy and renewal setting with the rest of its settings."""

    async def test_the_block_puts_them_back(self) -> None:
        policy = ReconnectPolicy(delay=0.05, max_delay=0.2)
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "u", "p", "t", "d", reconnect=policy, renew_access=False)
        default = default_connection_class()
        async with embedded_database():
            config = SurrealDBConnectionManager.get_config()
            assert config is not None
            assert (config.reconnect, config.renew_access) == (True, True)
            inside = default._settings_epoch()
        assert SurrealDBConnectionManager.get_config() == ConnectionConfig(_UNREACHABLE, "u", "p", "t", "d", policy, False)
        # Putting the outer settings back is a settings change too.
        assert default._settings_epoch() > inside


class TestResilienceState:
    """The new per-connection state has a ``_STATE`` entry each, so no connection shares it with another."""

    _NEW = {
        "reconnect": bool,
        "renew_access": bool,
        "listeners": dict,
        "listener_lock": type(threading.Lock()),
        "settings_epoch": int,
        "session_lock": type(threading.Lock()),
        "renewing": type(None),
    }

    def test_state_has_the_new_entries(self) -> None:
        factories = dict(connection_manager._STATE)
        for key, kind in self._NEW.items():
            assert key in factories, key
            assert type(factories[key]()) is kind, key
        assert factories["reconnect"]() is True
        assert factories["renew_access"]() is True
        assert factories["settings_epoch"]() == 0

    def test_each_connection_gets_its_own(self) -> None:
        SurrealDBConnectionManager.add_connection("rs_a", url="mem://", namespace="t", database="a")
        a = SurrealDBConnectionManager._manager_for("rs_a")
        default = default_connection_class()
        for key in ("listeners", "listener_lock", "session_lock"):
            assert vars(a)[_P + key] is not vars(default)[_P + key], key
            assert vars(a)[_P + key] is not vars(SurrealDBConnectionManager)[_P + key], key


# ==================== Identity key, stamp, stored session, renewal (Task 2) ====================


def _jwt(**claims: Any) -> str:
    """An unsigned JWT-shaped token carrying *claims*: the identity key reads claims without verifying anything."""

    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'HS512', 'typ': 'JWT'})}.{part(claims)}.c2lnbmF0dXJl"


#: The claims SurrealDB puts in a record user's token (measured): the identity, then the token's own.
_RECORD = {"NS": "ns", "DB": "db", "AC": "account", "ID": "user:alice", "iss": "SurrealDB"}


def _record_token(**changes: Any) -> str:
    claims = {**_RECORD, "exp": 2000, "iat": 1000, "nbf": 1000, "jti": "first"}
    claims.update(changes)
    return _jwt(**claims)


class _Stampable:
    """An object the manager can stamp (weakly referenced) and nothing talks to."""


class TestIdentityKey:
    """A token's identity is its claims without the ones that change at every issue (``exp``, ``iat``, ``nbf``,
    ``jti``): a renewed token of the same user keys the same, another user, access method, namespace or database
    does not."""

    def test_a_renewed_token_keys_the_same(self) -> None:
        first = _record_token()
        renewed = _record_token(exp=9000, iat=8000, nbf=8000, jti="second")
        assert first != renewed
        assert resilience.identity_key(first) == resilience.identity_key(renewed) == _RECORD
        assert resilience.key_hash(resilience.identity_key(first)) == resilience.key_hash(resilience.identity_key(renewed))

    @pytest.mark.parametrize("claim", ["ID", "AC", "NS", "DB"])
    def test_another_identity_keys_differently(self, claim: str) -> None:
        other = _record_token(**{claim: "other"})
        assert resilience.identity_key(other) != resilience.identity_key(_record_token())
        assert resilience.key_hash(resilience.identity_key(other)) != resilience.key_hash(
            resilience.identity_key(_record_token())
        )

    @pytest.mark.parametrize(
        "token",
        [
            "not-a-token",
            "a.b",
            "a.!!!.c",
            f"x.{base64.urlsafe_b64encode(b'[1, 2]').decode()}.y",
            f"x.{base64.urlsafe_b64encode(b'not json').decode()}.y",
            f"x.{base64.urlsafe_b64encode(bytes([0xFF, 0xFE])).decode()}.y",
        ],
    )
    def test_an_unreadable_token_keys_as_itself(self, token: str) -> None:
        assert resilience.identity_key(token) == token

    def test_the_hash_tells_a_token_from_claims_that_spell_it(self) -> None:
        assert resilience.key_hash("x") != resilience.key_hash({"x": None})
        # Canonical: the order the claims came in does not matter.
        assert resilience.key_hash({"a": 1, "b": 2}) == resilience.key_hash({"b": 2, "a": 1})

    def test_the_fingerprint_keeps_across_a_renewal(self) -> None:
        fingerprint = SurrealDBConnectionManager._fingerprint
        settings = ("ws://db/rpc", "ns", "db", "root")
        first = fingerprint(*settings, _record_token())
        assert first == fingerprint(*settings, _record_token(exp=9000, iat=8000, nbf=8000, jti="second"))
        assert first != fingerprint(*settings, _record_token(ID="user:bob"))
        assert first != fingerprint(*settings, None)
        assert first != fingerprint("ws://other/rpc", "ns", "db", "root", _record_token())


@pytest.fixture
def no_session() -> Iterator[None]:
    """The default connection's stored session and ``"auth"`` listeners empty for the test, and again after it."""
    default = default_connection_class()
    listeners: dict[str, list[Any]] = vars(default)[_P + "listeners"]
    saved = dict(listeners)
    listeners.clear()
    SurrealDBConnectionManager.clear_session()
    yield
    SurrealDBConnectionManager.clear_session()
    listeners.clear()
    listeners.update(saved)
    setattr(default, _P + "renewing", None)


def _auth_events() -> list[Any]:
    """Register a listener for the default connection's ``"auth"`` event; the list it appends the tokens to."""
    seen: list[Any] = []
    vars(default_connection_class())[_P + "listeners"].setdefault("auth", []).append(seen.append)
    return seen


def _stored() -> AuthTokens | None:
    access = SurrealDBConnectionManager.get_session_token()
    return None if access is None else AuthTokens(access, SurrealDBConnectionManager.get_refresh_token())


@pytest.mark.usefixtures("no_session")
class TestIdentityStamp:
    """What the manager records when it sets a client's identity: who, whether a reconnect restores it, what it put
    on the client, and a serial that is new at every stamp."""

    def test_it_still_indexes_as_fingerprint_then_replayable(self) -> None:
        client = _Stampable()
        SurrealDBConnectionManager._stamp_identity(client, replayable=False, fingerprint="fp")
        stamp = SurrealDBConnectionManager._identity_of(client)
        assert isinstance(stamp, resilience.IdentityStamp)
        assert (stamp[0], stamp[1]) == ("fp", False)
        assert (stamp.fingerprint, stamp.replayable, stamp.kind) == ("fp", False, "unstored")

    def test_every_stamp_has_a_new_serial(self) -> None:
        client = _Stampable()
        SurrealDBConnectionManager._stamp_identity(client, replayable=True, fingerprint="fp")
        first = SurrealDBConnectionManager._identity_of(client)
        SurrealDBConnectionManager._stamp_identity(client, replayable=True, fingerprint="fp")
        second = SurrealDBConnectionManager._identity_of(client)
        assert first is not None and second is not None
        assert first.serial != second.serial
        assert first != second
        assert first.same_identity(second)

    def test_the_kind_is_what_the_manager_put_on_the_client(self) -> None:
        client = _Stampable()
        SurrealDBConnectionManager._stamp_identity(client, replayable=True)
        assert getattr(SurrealDBConnectionManager._identity_of(client), "kind", None) == "configured"
        SurrealDBConnectionManager._set_stored(AuthTokens(_record_token()))
        SurrealDBConnectionManager._stamp_identity(client, replayable=True)
        assert getattr(SurrealDBConnectionManager._identity_of(client), "kind", None) == "stored"
        SurrealDBConnectionManager._stamp_identity(client, replayable=False)
        assert getattr(SurrealDBConnectionManager._identity_of(client), "kind", None) == "unstored"
        SurrealDBConnectionManager._stamp_identity(client, replayable=True, fingerprint="fp", kind="configured")
        assert getattr(SurrealDBConnectionManager._identity_of(client), "kind", None) == "configured"

    def test_same_identity_reads_the_fingerprint_and_replayable_only(self) -> None:
        stamp = resilience.IdentityStamp.new("fp", True, "stored")
        assert stamp.same_identity(resilience.IdentityStamp.new("fp", True, "configured"))
        assert not stamp.same_identity(resilience.IdentityStamp.new("other", True, "stored"))
        assert not stamp.same_identity(resilience.IdentityStamp.new("fp", False, "stored"))
        assert not stamp.same_identity(None)


@pytest.mark.usefixtures("no_session")
class TestStoredSession:
    """Every write of the stored session goes through ``_set_stored``: compare-and-set, one ``"auth"`` event per
    change and none when nothing changed."""

    def test_an_unconditional_set_stores_and_announces(self) -> None:
        events = _auth_events()
        pair = AuthTokens("access", "refresh")
        assert SurrealDBConnectionManager._set_stored(pair) is True
        assert _stored() == pair
        assert events == [pair]
        assert SurrealDBConnectionManager._set_stored(pair) is True
        assert events == [pair]  # nothing changed: nothing announced

    def test_a_compare_and_set_replaces_only_the_expected_pair(self) -> None:
        events = _auth_events()
        first, second, third = AuthTokens("a1", "r1"), AuthTokens("a2", "r2"), AuthTokens("a3", "r3")
        assert SurrealDBConnectionManager._set_stored(first, expected=None) is True
        assert SurrealDBConnectionManager._set_stored(third, expected=second) is False
        assert _stored() == first
        assert SurrealDBConnectionManager._set_stored(second, expected=first) is True
        assert _stored() == second
        assert events == [first, second]

    def test_forgetting_announces_none_once(self) -> None:
        events = _auth_events()
        SurrealDBConnectionManager._set_stored(AuthTokens("a", "r"))
        SurrealDBConnectionManager.clear_session()
        SurrealDBConnectionManager.clear_session()
        assert _stored() is None
        assert events == [AuthTokens("a", "r"), None]

    def test_only_set_stored_writes_the_two_fields(self) -> None:
        source = Path(connection_manager.__file__).read_text(encoding="utf-8")
        writers = set()
        for function in ast.walk(ast.parse(source)):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(function):
                targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
                if not isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                    continue
                for target in targets:
                    for leaf in ast.walk(target) if target is not None else ():
                        if isinstance(leaf, ast.Attribute) and leaf.attr in {"__session_token", "__refresh_token"}:
                            writers.add(function.name)
        assert writers == {"_set_stored"}

    async def test_a_listener_that_raises_is_logged_and_the_others_still_run(self, caplog: pytest.LogCaptureFixture) -> None:
        listeners = vars(default_connection_class())[_P + "listeners"].setdefault("auth", [])

        def broken(tokens: Any) -> None:
            raise RuntimeError("listener bug")

        listeners.append(broken)
        events = _auth_events()
        with caplog.at_level("ERROR", logger="surreal_orm_lite.connection_manager"):
            SurrealDBConnectionManager._set_stored(AuthTokens("a"))
        assert events == [AuthTokens("a")]
        assert "listener bug" in caplog.text

    async def test_a_coroutine_listener_runs_as_a_task_of_the_loop(self) -> None:
        seen: list[Any] = []
        done = asyncio.Event()

        async def listener(tokens: Any) -> None:
            seen.append(tokens)
            done.set()

        vars(default_connection_class())[_P + "listeners"].setdefault("auth", []).append(listener)
        SurrealDBConnectionManager._set_stored(AuthTokens("a"))
        assert seen == []  # scheduled, not awaited by the writer
        async with asyncio.timeout(2):
            await done.wait()
        assert seen == [AuthTokens("a")]

    def test_a_coroutine_listener_without_a_loop_is_dropped_quietly(self, caplog: pytest.LogCaptureFixture) -> None:
        async def listener(tokens: Any) -> None:
            raise AssertionError("never run")

        vars(default_connection_class())[_P + "listeners"].setdefault("auth", []).append(listener)
        with caplog.at_level("WARNING", logger="surreal_orm_lite.connection_manager"):
            SurrealDBConnectionManager._set_stored(AuthTokens("a"))
        assert "no running event loop" in caplog.text


class _FakeRefresher:
    """The short-lived client ``_renew_stored`` exchanges the refresh token on: counts the exchanges, waits for
    ``release`` when asked to, then answers ``answer`` (a pair) or raises it (an exception)."""

    def __init__(self, answer: Any, *, hold: bool = False, before_answer: Any = None, revoke_answer: Any = None) -> None:
        self.answer = answer
        self.revoke_answer = revoke_answer
        self.calls: list[Any] = []
        self.revoked: list[Any] = []
        self.started = threading.Event()
        self.release = threading.Event()
        if not hold:
            self.release.set()
        self.before_answer = before_answer
        self.lock = threading.Lock()

    async def refresh(self, tokens: Any) -> Any:
        with self.lock:
            self.calls.append(tokens)
        self.started.set()
        while not self.release.is_set():
            await asyncio.sleep(0.005)
        if self.before_answer is not None:
            self.before_answer()
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    async def revoke(self, tokens: Any) -> None:
        with self.lock:
            self.revoked.append(tokens)
        self.started.set()
        while not self.release.is_set():
            await asyncio.sleep(0.005)
        if isinstance(self.revoke_answer, BaseException):
            raise self.revoke_answer


@pytest.fixture
def fake_refresher(monkeypatch: pytest.MonkeyPatch, no_session: None) -> Any:
    """Install a :class:`_FakeRefresher` as the default connection's short-lived client; returns a setter."""
    default = default_connection_class()

    def install(refresher: _FakeRefresher, *, opening: BaseException | None = None) -> _FakeRefresher:
        @contextlib.asynccontextmanager
        async def ephemeral(cls: Any) -> AsyncIterator[Any]:
            if opening is not None:
                raise opening
            yield refresher

        monkeypatch.setattr(default, "ephemeral_client", classmethod(ephemeral))
        return refresher

    return install


#: The stored pair and its renewal: tokens of one record user, as the server issues them.
_SPENT = AuthTokens(_record_token(ID="user:carol"), "spent-refresh")
_NEW = AuthTokens(_record_token(ID="user:carol", exp=9000, iat=8000, nbf=8000, jti="renewed"), "new-refresh")
#: Another record user's pair, stored by an identity call while a renewal runs.
_OTHER = AuthTokens(_record_token(ID="user:dave"), "other-refresh")


def _renewing() -> Any:
    return vars(default_connection_class())[_P + "renewing"]


class TestRenewStored:
    """The stored refresh token has one owner: ``_renew_stored`` spends it once per connection, whatever the number
    of callers and event loops, and stores the outcome with a compare-and-set."""

    async def test_concurrent_callers_on_two_loops_share_one_exchange(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(_sdk.Tokens(_NEW.access, _NEW.refresh), hold=True))
        events = _auth_events()
        SurrealDBConnectionManager._set_stored(_SPENT)
        first = asyncio.ensure_future(SurrealDBConnectionManager._renew_stored(_SPENT))
        await asyncio.to_thread(refresher.started.wait, 5)
        second = asyncio.ensure_future(SurrealDBConnectionManager._renew_stored(_SPENT))
        other_loop: list[Any] = []

        def on_another_loop() -> None:
            try:
                other_loop.append(asyncio.run(SurrealDBConnectionManager._renew_stored(_SPENT)))
            except BaseException as exc:  # reported by the assertion below
                other_loop.append(exc)

        thread = threading.Thread(target=on_another_loop)
        thread.start()
        pending = _renewing()
        assert pending is not None
        async with asyncio.timeout(5):
            # Both waiters (this loop's second call, the other loop's call) wait on the renewal in progress.
            while len(getattr(pending, "_done_callbacks", ())) < 2:
                await asyncio.sleep(0.005)
        refresher.release.set()
        results = [await first, await second]
        await asyncio.to_thread(thread.join, 5)

        assert results + other_loop == [_NEW, _NEW, _NEW]
        assert len(refresher.calls) == 1
        assert (refresher.calls[0].access, refresher.calls[0].refresh) == (_SPENT.access, _SPENT.refresh)
        assert _stored() == _NEW
        assert events == [_SPENT, _NEW]
        assert _renewing() is None

    async def test_a_pair_already_renewed_is_returned_without_an_exchange(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange")))
        SurrealDBConnectionManager._set_stored(_NEW)
        assert await SurrealDBConnectionManager._renew_stored(_SPENT) == _NEW
        assert refresher.calls == []

    @pytest.mark.parametrize("stored", [None, AuthTokens(_SPENT.access)])
    async def test_a_forgotten_pair_raises_without_an_exchange(self, fake_refresher: Any, stored: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange")))
        SurrealDBConnectionManager._set_stored(stored)
        with pytest.raises(SurrealDbAuthenticationError):
            await SurrealDBConnectionManager._renew_stored(_SPENT)
        assert refresher.calls == []
        assert _stored() == stored

    async def test_a_refusal_forgets_the_refresh_token(self, fake_refresher: Any) -> None:
        refused = _sdk.ServerError("NotAllowed", "There was a problem with authentication")
        fake_refresher(_FakeRefresher(refused))
        SurrealDBConnectionManager._set_stored(_SPENT)
        events = _auth_events()
        with pytest.raises(SurrealDbAuthenticationError) as caught:
            await SurrealDBConnectionManager._renew_stored(_SPENT)
        assert caught.value.__cause__ is refused
        assert _stored() == AuthTokens(_SPENT.access, None)
        assert events == [AuthTokens(_SPENT.access, None)]
        assert _renewing() is None

    async def test_a_refusal_after_another_rotation_keeps_the_rotated_pair(self, fake_refresher: Any) -> None:
        rotated = AuthTokens("rotated-access", "rotated-refresh")
        fake_refresher(
            _FakeRefresher(
                _sdk.ServerError("NotAllowed", "There was a problem with authentication"),
                before_answer=lambda: SurrealDBConnectionManager._set_stored(rotated),
            )
        )
        SurrealDBConnectionManager._set_stored(_SPENT)
        with pytest.raises(SurrealDbAuthenticationError):
            await SurrealDBConnectionManager._renew_stored(_SPENT)
        assert _stored() == rotated
        assert _renewing() is None

    @pytest.mark.parametrize("failure", ["exchange", "opening"])
    async def test_a_connection_failure_keeps_the_pair(self, fake_refresher: Any, failure: str) -> None:
        if failure == "exchange":
            fake_refresher(_FakeRefresher(_sdk.ConnectionUnavailableError("the connection is gone")))
        else:
            opening = SurrealDbConnectionError("Can't connect to the database.")
            fake_refresher(_FakeRefresher(AssertionError("no exchange")), opening=opening)
        SurrealDBConnectionManager._set_stored(_SPENT)
        events = _auth_events()
        with pytest.raises(SurrealDbConnectionError):
            await SurrealDBConnectionManager._renew_stored(_SPENT)
        assert _stored() == _SPENT
        assert events == []
        assert _renewing() is None

    async def test_a_server_without_refresh_tokens_raises_an_authentication_error(self, fake_refresher: Any) -> None:
        unavailable = _sdk.UnavailableFeatureError("refresh-tokens", "2.7.0", "3.0.0")
        fake_refresher(_FakeRefresher(unavailable))
        SurrealDBConnectionManager._set_stored(_SPENT)
        with pytest.raises(SurrealDbAuthenticationError) as caught:
            await SurrealDBConnectionManager._renew_stored(_SPENT)
        assert caught.value.__cause__ is unavailable
        assert _stored() == _SPENT
        assert _renewing() is None

    async def test_a_cancelled_owner_releases_the_waiters_and_keeps_the_pair(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(_sdk.Tokens(_NEW.access, _NEW.refresh), hold=True))
        SurrealDBConnectionManager._set_stored(_SPENT)
        owner = asyncio.ensure_future(SurrealDBConnectionManager._renew_stored(_SPENT))
        await asyncio.to_thread(refresher.started.wait, 5)
        waiter = asyncio.ensure_future(SurrealDBConnectionManager._renew_stored(_SPENT))
        await asyncio.sleep(0.05)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        with pytest.raises(SurrealDbConnectionError):
            await waiter
        assert _stored() == _SPENT
        assert _renewing() is None

    async def test_a_cancelled_waiter_does_not_cancel_the_renewal(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(_sdk.Tokens(_NEW.access, _NEW.refresh), hold=True))
        SurrealDBConnectionManager._set_stored(_SPENT)
        owner = asyncio.ensure_future(SurrealDBConnectionManager._renew_stored(_SPENT))
        await asyncio.to_thread(refresher.started.wait, 5)
        waiter = asyncio.ensure_future(SurrealDBConnectionManager._renew_stored(_SPENT))
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        refresher.release.set()
        assert await owner == _NEW
        assert _stored() == _NEW

    @pytest.mark.parametrize("when", ["before", "during"])
    async def test_another_identity_stored_meanwhile_is_never_handed_back(self, fake_refresher: Any, when: str) -> None:
        def store_other() -> None:
            SurrealDBConnectionManager._set_stored(_OTHER)

        refresher = fake_refresher(
            _FakeRefresher(_sdk.Tokens(_NEW.access, _NEW.refresh), before_answer=store_other if when == "during" else None)
        )
        SurrealDBConnectionManager._set_stored(_OTHER if when == "before" else _SPENT)
        with pytest.raises(SurrealDbAuthenticationError, match="another session was stored"):
            await SurrealDBConnectionManager._renew_stored(_SPENT)
        assert len(refresher.calls) == (1 if when == "during" else 0)
        assert _stored() == _OTHER, "the session stored meanwhile stays"
        assert _renewing() is None

    async def test_a_waiter_gets_the_same_refusal_when_another_identity_was_stored(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(_sdk.Tokens(_NEW.access, _NEW.refresh), hold=True))
        SurrealDBConnectionManager._set_stored(_SPENT)
        owner = asyncio.ensure_future(SurrealDBConnectionManager._renew_stored(_SPENT))
        await asyncio.to_thread(refresher.started.wait, 5)
        waiter = asyncio.ensure_future(SurrealDBConnectionManager._renew_stored(_SPENT))
        await asyncio.sleep(0.05)
        SurrealDBConnectionManager._set_stored(_OTHER)
        refresher.release.set()
        for call in (owner, waiter):
            with pytest.raises(SurrealDbAuthenticationError, match="another session was stored"):
                await call
        assert _stored() == _OTHER

    async def test_the_same_identity_stored_during_the_exchange_is_what_is_handed_back(self, fake_refresher: Any) -> None:
        stored_meanwhile = AuthTokens(_record_token(ID="user:carol", jti="signed-in-again"), "again-refresh")
        fake_refresher(
            _FakeRefresher(
                _sdk.Tokens(_NEW.access, _NEW.refresh),
                before_answer=lambda: SurrealDBConnectionManager._set_stored(stored_meanwhile),
            )
        )
        SurrealDBConnectionManager._set_stored(_SPENT)
        assert await SurrealDBConnectionManager._renew_stored(_SPENT) == stored_meanwhile, (
            "the stored pair, never the exchange's pair that was not stored"
        )
        assert _stored() == stored_meanwhile


class _CarriedClient:
    """This loop's cached client, as far as ``refresh_tokens()`` looks at it: what it was authenticated with."""

    def __init__(self) -> None:
        self.authenticated: list[str] = []

    async def authenticate(self, token: str) -> None:
        self.authenticated.append(token)


@pytest.fixture
def cached_client() -> Iterator[Any]:
    """Cache a :class:`_CarriedClient` for this event loop on the default connection; returns a function that stamps
    it as *kind* and returns it."""
    default = default_connection_class()
    clients = vars(default)[_P + "clients"]
    loop = asyncio.get_event_loop()
    saved = clients.get(loop)

    def install(kind: resilience.StampKind) -> _CarriedClient:
        client = _CarriedClient()
        clients[loop] = client
        SurrealDBConnectionManager._stamp_identity(client, replayable=kind != "unstored", kind=kind)
        return client

    yield install
    if saved is None:
        clients.pop(loop, None)
    else:
        clients[loop] = saved


def _pair(tokens: Any) -> tuple[Any, Any]:
    return (tokens.access, tokens.refresh)


class TestTokenOperations:
    """``refresh_tokens()`` and ``revoke_tokens()`` act on the stored session through its one owner (AC-13, AC-22)."""

    @pytest.fixture(autouse=True)
    def _unreachable(self, unset_default: None) -> None:
        """A server URL nothing listens on: the short-lived client is the fake, nothing else is opened."""
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "root", "root", "ns", "db")

    async def test_refresh_tokens_renews_stores_announces_and_returns_the_pair(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(_sdk.Tokens(_NEW.access, _NEW.refresh)))
        SurrealDBConnectionManager._set_stored(_SPENT)
        events = _auth_events()
        assert await SurrealDBConnectionManager.refresh_tokens() == _NEW
        assert [_pair(tokens) for tokens in refresher.calls] == [_pair(_SPENT)]
        assert _stored() == _NEW
        assert events == [_NEW]

    @pytest.mark.parametrize("kind", ["stored", "unstored", "configured"])
    async def test_only_a_client_carrying_the_stored_session_takes_the_new_access_token(
        self, fake_refresher: Any, cached_client: Any, kind: resilience.StampKind
    ) -> None:
        spent = AuthTokens(_record_token(), "first-refresh")
        renewed = AuthTokens(_record_token(iat=9000, exp=12600, jti="second"), "second-refresh")
        fake_refresher(_FakeRefresher(_sdk.Tokens(renewed.access, renewed.refresh)))
        SurrealDBConnectionManager._set_stored(spent)
        client = cached_client(kind)
        before = SurrealDBConnectionManager._identity_of(client)
        assert await SurrealDBConnectionManager.refresh_tokens() == renewed
        stamp = SurrealDBConnectionManager._identity_of(client)
        if kind == "stored":
            assert client.authenticated == [renewed.access]
            assert stamp is not None and before is not None
            assert stamp.kind == "stored" and stamp.serial != before.serial
            assert stamp.same_identity(before), "a renewal is not an identity change"
        else:
            assert client.authenticated == []
            assert stamp is before

    async def test_a_client_that_cannot_take_the_new_token_keeps_the_renewed_session(
        self, fake_refresher: Any, cached_client: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake_refresher(_FakeRefresher(_sdk.Tokens(_NEW.access, _NEW.refresh)))
        SurrealDBConnectionManager._set_stored(_SPENT)
        client = cached_client("stored")

        async def failing(token: str) -> None:
            raise _sdk.ConnectionUnavailableError("the connection is gone")

        client.authenticate = failing
        with caplog.at_level("WARNING", logger="surreal_orm_lite.connection_manager"):
            assert await SurrealDBConnectionManager.refresh_tokens() == _NEW
        assert _stored() == _NEW
        assert "new access token" in caplog.text
        assert _NEW.access not in caplog.text

    async def test_another_identity_set_while_the_new_token_is_carried_is_left_on_the_client(
        self, fake_refresher: Any, cached_client: Any
    ) -> None:
        fake_refresher(_FakeRefresher(_sdk.Tokens(_NEW.access, _NEW.refresh)))
        SurrealDBConnectionManager._set_stored(_SPENT)
        client = cached_client("stored")
        landed: list[Any] = []

        async def overtaken(token: str) -> None:
            client.token = token
            # Another task's authenticate() lands on this client while the new token is on its way.
            client.token = _OTHER.access
            SurrealDBConnectionManager._set_stored(_OTHER)
            SurrealDBConnectionManager._stamp_identity(client, replayable=True, kind="stored", access=_OTHER.access)
            landed.append(SurrealDBConnectionManager._identity_of(client))

        client.authenticate = overtaken
        assert await SurrealDBConnectionManager.refresh_tokens() == _NEW
        assert SurrealDBConnectionManager._identity_of(client) == landed[0], "the other identity's stamp stays"
        assert client.token == _OTHER.access

    @pytest.mark.parametrize("operation", ["refresh_tokens", "revoke_tokens"])
    @pytest.mark.parametrize("stored", [None, AuthTokens("an-access-token")], ids=["no-session", "no-refresh-token"])
    async def test_without_a_refresh_token_nothing_is_opened(
        self, fake_refresher: Any, operation: str, stored: AuthTokens | None
    ) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange")), opening=AssertionError("not opened"))
        SurrealDBConnectionManager._set_stored(stored)
        with pytest.raises(SurrealDbAuthenticationError, match="No refresh token is stored"):
            await getattr(SurrealDBConnectionManager, operation)()
        assert refresher.calls == [] and refresher.revoked == []
        assert _stored() == stored

    @pytest.mark.parametrize("operation", ["refresh_tokens", "revoke_tokens"])
    async def test_a_server_without_refresh_tokens_gives_the_sdk_error_as_the_cause(
        self, fake_refresher: Any, operation: str
    ) -> None:
        unavailable = _sdk.UnavailableFeatureError("refresh-tokens", "2.7.0", "3.0.0")
        fake_refresher(_FakeRefresher(unavailable, revoke_answer=unavailable))
        SurrealDBConnectionManager._set_stored(_SPENT)
        with pytest.raises(SurrealDbAuthenticationError) as caught:
            await getattr(SurrealDBConnectionManager, operation)()
        assert caught.value.__cause__ is unavailable
        assert _stored() == _SPENT
        assert _renewing() is None

    async def test_revoke_tokens_revokes_and_forgets_the_refresh_token(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange")))
        SurrealDBConnectionManager._set_stored(_SPENT)
        events = _auth_events()
        assert await SurrealDBConnectionManager.revoke_tokens() is None
        assert [_pair(tokens) for tokens in refresher.revoked] == [_pair(_SPENT)]
        assert refresher.calls == []
        assert _stored() == AuthTokens(_SPENT.access, None)
        assert events == [AuthTokens(_SPENT.access, None)]
        assert _renewing() is None

    async def test_a_refused_revocation_forgets_the_refresh_token(self, fake_refresher: Any) -> None:
        refused = _sdk.ServerError("NotAllowed", "There was a problem with authentication")
        fake_refresher(_FakeRefresher(AssertionError("no exchange"), revoke_answer=refused))
        SurrealDBConnectionManager._set_stored(_SPENT)
        with pytest.raises(SurrealDbAuthenticationError) as caught:
            await SurrealDBConnectionManager.revoke_tokens()
        assert caught.value.__cause__ is refused
        assert _stored() == AuthTokens(_SPENT.access, None)
        assert _renewing() is None

    @pytest.mark.parametrize("failure", ["exchange", "opening"])
    async def test_a_revocation_that_lost_the_connection_keeps_the_pair(self, fake_refresher: Any, failure: str) -> None:
        if failure == "exchange":
            gone = _sdk.ConnectionUnavailableError("the connection is gone")
            fake_refresher(_FakeRefresher(AssertionError("no exchange"), revoke_answer=gone))
        else:
            fake_refresher(_FakeRefresher(AssertionError("no exchange")), opening=SurrealDbConnectionError("no"))
        SurrealDBConnectionManager._set_stored(_SPENT)
        with pytest.raises(SurrealDbConnectionError):
            await SurrealDBConnectionManager.revoke_tokens()
        assert _stored() == _SPENT
        assert _renewing() is None

    async def test_revoke_tokens_waits_for_the_renewal_in_progress(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(_sdk.Tokens(_NEW.access, _NEW.refresh), hold=True))
        SurrealDBConnectionManager._set_stored(_SPENT)
        renewal = asyncio.ensure_future(SurrealDBConnectionManager.refresh_tokens())
        await asyncio.to_thread(refresher.started.wait, 5)
        revocation = asyncio.ensure_future(SurrealDBConnectionManager.revoke_tokens())
        await asyncio.sleep(0.05)
        assert refresher.revoked == [], "nothing is revoked while the token is being exchanged"
        refresher.release.set()
        assert await renewal == _NEW
        await revocation
        assert [_pair(tokens) for tokens in refresher.revoked] == [_pair(_NEW)]
        assert _stored() == AuthTokens(_NEW.access, None)

    async def test_a_renewal_waits_for_the_revocation_in_progress(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange"), hold=True))
        SurrealDBConnectionManager._set_stored(_SPENT)
        revocation = asyncio.ensure_future(SurrealDBConnectionManager.revoke_tokens())
        await asyncio.to_thread(refresher.started.wait, 5)
        renewal = asyncio.ensure_future(SurrealDBConnectionManager._renew_stored(_SPENT))
        await asyncio.sleep(0.05)
        refresher.release.set()
        await revocation
        with pytest.raises(SurrealDbAuthenticationError):
            await renewal
        assert refresher.calls == [], "a revoked token is never exchanged"
        assert _stored() == AuthTokens(_SPENT.access, None)
        assert _renewing() is None

    async def test_a_cancelled_revocation_releases_the_waiters_and_keeps_the_pair(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange"), hold=True))
        SurrealDBConnectionManager._set_stored(_SPENT)
        revocation = asyncio.ensure_future(SurrealDBConnectionManager.revoke_tokens())
        await asyncio.to_thread(refresher.started.wait, 5)
        waiter = asyncio.ensure_future(SurrealDBConnectionManager._renew_stored(_SPENT))
        await asyncio.sleep(0.05)
        revocation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await revocation
        with pytest.raises(SurrealDbConnectionError):
            await waiter
        assert _stored() == _SPENT
        assert _renewing() is None

    async def test_on_the_embedded_engine_both_raise_before_anything_is_sent(self) -> None:
        if not _embedded_engine_available():
            pytest.skip("the embedded engine is not available")
        async with embedded_database():
            SurrealDBConnectionManager._set_stored(AuthTokens("an-access-token", "a-refresh-token"))
            try:
                for operation in (SurrealDBConnectionManager.refresh_tokens, SurrealDBConnectionManager.revoke_tokens):
                    with pytest.raises(SurrealDbAuthenticationError, match="embedded"):
                        await operation()
                assert _stored() == AuthTokens("an-access-token", "a-refresh-token")
            finally:
                SurrealDBConnectionManager.clear_session()


# ==================== Connection errors: retryable, may_have_run, tokens ====================


class TestErrorAttributes:
    """The flags a caller reads on a connection or authentication error are declared on the classes, with defaults."""

    def test_a_connection_error_is_retryable_did_not_run_and_carries_no_tokens(self) -> None:
        error = SurrealDbConnectionError("the connection is gone")
        assert error.retryable is True
        assert error.may_have_run is False
        assert error.tokens is None

    @pytest.mark.parametrize("name", ["retryable", "may_have_run", "tokens"])
    def test_the_connection_error_class_declares_it(self, name: str) -> None:
        assert name in vars(SurrealDbConnectionError)

    def test_an_authentication_error_carries_no_tokens(self) -> None:
        assert SurrealDbAuthenticationError("refused").tokens is None
        assert "tokens" in vars(SurrealDbAuthenticationError)

    def test_an_instance_value_leaves_the_class_default(self) -> None:
        error = SurrealDbConnectionError("in flight")
        error.may_have_run = True
        error.retryable = False
        assert SurrealDbConnectionError("other").may_have_run is False
        assert SurrealDbConnectionError("other").retryable is True


class _WsClient:
    """A client the frontier does not know as HTTP: whether a request ran is what the call itself recorded."""


# Local classes named as aiohttp's "never connected" errors: the frontier matches them by name, in the cause's MRO.
class ClientConnectorError(OSError):
    pass


class ConnectionTimeoutError(TimeoutError):
    pass


class _RefusedConnection(ClientConnectorError):
    pass


class ServerDisconnectedError(OSError):
    pass


def _http_client() -> Any:
    """A real SDK HTTP client, never used to send anything."""
    return _sdk.SdkAsyncHttpConnection("http://127.0.0.1:9")


def _with_cause(error: BaseException, cause: BaseException | None) -> BaseException:
    error.__cause__ = cause
    return error


async def _failed(client: Any, error: BaseException, *, reached: bool = False) -> SurrealDbConnectionError:
    """The error a frontier call on *client* raises when the SDK raises *error*; *reached*: the request had been let
    through to the transport."""

    async def operation(_c: Any) -> None:
        if reached:
            _client._reached_transport.set(True)
        raise error

    with pytest.raises(SurrealDbConnectionError) as caught:
        await _client._sdk_call(client, operation)
    assert caught.value.__cause__ is error
    return caught.value


class TestMayHaveRun:
    """``may_have_run`` is ``True`` only for a request handed to the transport whose answer never came."""

    @pytest.mark.parametrize("reached", [True, False])
    async def test_an_unavailable_connection_follows_whether_the_request_reached_the_transport(self, reached: bool) -> None:
        error = await _failed(_WsClient(), _sdk.ConnectionUnavailableError("the connection is gone"), reached=reached)
        assert error.may_have_run is reached
        assert error.retryable is True

    @pytest.mark.parametrize("reached", [True, False])
    async def test_a_timeout_follows_whether_the_request_reached_the_transport(self, reached: bool) -> None:
        error = await _failed(_WsClient(), _sdk.TransportTimeoutError("timed out while querying"), reached=reached)
        assert error.may_have_run is reached
        assert error.retryable is False

    async def test_a_previous_call_that_reached_the_transport_does_not_count(self) -> None:
        _client._reached_transport.set(True)
        error = await _failed(_WsClient(), _sdk.ConnectionUnavailableError("the connection is gone"))
        assert error.may_have_run is False

    @pytest.mark.parametrize("http", [True, False], ids=["http", "ws"])
    async def test_an_http_401_did_not_run(self, http: bool) -> None:
        client = _http_client() if http else _WsClient()
        refused = _sdk.HttpStatusError(401, "The access method 'a' does not exist", "http://db/rpc")
        error = await _failed(client, refused, reached=True)
        assert error.may_have_run is False
        assert error.retryable is False

    async def test_an_unreadable_response_did_not_run(self) -> None:
        error = await _failed(_WsClient(), _sdk.UnexpectedResponseError("unreadable"), reached=True)
        assert error.may_have_run is False

    @pytest.mark.parametrize(
        "error_class", [_sdk.ConnectionUnavailableError, _sdk.TransportTimeoutError], ids=["unavailable", "timeout"]
    )
    @pytest.mark.parametrize(
        ("cause", "may_have_run"),
        [
            (ClientConnectorError("connect call failed"), False),
            (ConnectionTimeoutError("connection timeout"), False),
            (_RefusedConnection("refused"), False),
            (ServerDisconnectedError("server disconnected"), True),
            (TimeoutError("no answer"), True),
            (None, True),
        ],
        ids=["connector", "connect-timeout", "connector-subclass", "disconnected", "read-timeout", "no-cause"],
    )
    async def test_over_http_a_request_ran_unless_the_client_never_connected(
        self, error_class: type[BaseException], cause: BaseException | None, may_have_run: bool
    ) -> None:
        sdk_error = _with_cause(error_class("could not reach http://db/rpc"), cause)
        error = await _failed(_http_client(), sdk_error)
        assert error.may_have_run is may_have_run
        assert error.retryable is (error_class is _sdk.ConnectionUnavailableError)

    async def test_over_http_the_context_is_not_read(self) -> None:
        cause = ClientConnectorError("connect call failed")
        sdk_error = _with_cause(_sdk.ConnectionUnavailableError("could not reach http://db/rpc"), cause)
        error = await _failed(_http_client(), sdk_error, reached=True)
        assert error.may_have_run is False

    def test_connection_error_alone_says_nothing_ran(self) -> None:
        error = _client.connection_error(_sdk.ConnectionUnavailableError("the connection is gone"))
        assert error.may_have_run is False
        assert error.retryable is True


# ==================== Sign-in exchange: no shared client holds a refresh token (I3) ====================

_EXCHANGED = AuthTokens("exchanged-access", "exchanged-refresh")


class _FakeExchanger:
    """The short-lived client a ``signin()``/``signup()`` exchanges the credentials on: records the calls, answers
    ``answer`` (SDK tokens) or raises it."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[tuple[str, Any]] = []

    async def _answer(self, method: str, payload: Any) -> Any:
        self.calls.append((method, payload))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    async def signin(self, payload: Any) -> Any:
        return await self._answer("signin", payload)

    async def signup(self, payload: Any) -> Any:
        return await self._answer("signup", payload)


class _FakeShared:
    """This loop's shared client: only takes a token (it has no ``signin``/``signup``, so an exchange there fails),
    raising *failure* when given."""

    def __init__(self, failure: BaseException | None = None) -> None:
        self.failure = failure
        self.tokens: list[str] = []

    async def authenticate(self, token: str) -> None:
        self.tokens.append(token)
        if self.failure is not None:
            raise self.failure


@pytest.fixture
def exchange(monkeypatch: pytest.MonkeyPatch, unset_default: None, no_session: None) -> Any:
    """The default connection set on an unreachable URL, with *shared* as this loop's client and *exchanger* as the
    short-lived client; returns the installer."""
    default = default_connection_class()
    SurrealDBConnectionManager.set_connection(_UNREACHABLE, "root", "root", "ns", "db")

    def install(shared: _FakeShared, exchanger: _FakeExchanger) -> None:
        @contextlib.asynccontextmanager
        async def identity_client(cls: Any) -> AsyncIterator[tuple[Any, bool]]:
            yield shared, False

        @contextlib.asynccontextmanager
        async def ephemeral(cls: Any) -> AsyncIterator[Any]:
            yield exchanger

        monkeypatch.setattr(default, "_identity_client", classmethod(identity_client))
        monkeypatch.setattr(default, "ephemeral_client", classmethod(ephemeral))

    return install


async def _sign(operation: str, *, store: bool) -> AuthTokens:
    if operation == "signin":
        return await SurrealDBConnectionManager.signin(access="acct", variables={"email": "e"}, store=store)
    return await SurrealDBConnectionManager.signup(access="acct", variables={"email": "e"}, store=store)


@pytest.mark.parametrize("store", [True, False], ids=["store", "no-store"])
@pytest.mark.parametrize("operation", ["signin", "signup"])
class TestSigninExchange:
    """On a server URL the credentials are exchanged on a short-lived client, then the shared client is given the
    access token only; when that second step fails, the error carries the tokens obtained and nothing changes."""

    async def test_the_shared_client_only_gets_the_access_token(self, exchange: Any, operation: str, store: bool) -> None:
        shared, exchanger = _FakeShared(), _FakeExchanger(_sdk.Tokens(_EXCHANGED.access, _EXCHANGED.refresh))
        exchange(shared, exchanger)
        events = _auth_events()

        tokens = await _sign(operation, store=store)

        assert tokens == _EXCHANGED
        assert [method for method, _ in exchanger.calls] == [operation]
        assert shared.tokens == [_EXCHANGED.access]
        assert _stored() == (_EXCHANGED if store else None)
        assert events == ([_EXCHANGED] if store else [])
        stamp = SurrealDBConnectionManager._identity_of(shared)
        assert stamp is not None and stamp.kind == ("stored" if store else "unstored")

    @pytest.mark.parametrize(
        ("failure", "raised", "retryable"),
        [
            (_sdk.ServerError("NotAllowed", "the token is refused"), SurrealDbAuthenticationError, None),
            (_sdk.ConnectionUnavailableError("the connection is gone"), SurrealDbConnectionError, True),
            (_sdk.TransportTimeoutError("no answer in time"), SurrealDbConnectionError, False),
            (SurrealDbConnectionError("this client was retired"), SurrealDbConnectionError, True),
        ],
        ids=["refused", "unavailable", "timeout", "orm-refusal"],
    )
    async def test_a_failed_second_step_carries_the_tokens_and_changes_nothing(
        self,
        exchange: Any,
        operation: str,
        store: bool,
        failure: BaseException,
        raised: type[Exception],
        retryable: bool | None,
    ) -> None:
        shared, exchanger = _FakeShared(failure), _FakeExchanger(_sdk.Tokens(_EXCHANGED.access, _EXCHANGED.refresh))
        exchange(shared, exchanger)
        SurrealDBConnectionManager._stamp_identity(shared, replayable=True, kind="configured")
        before = SurrealDBConnectionManager._identity_of(shared)
        events = _auth_events()

        with pytest.raises(raised) as caught:
            await _sign(operation, store=store)

        assert type(caught.value) is raised
        assert caught.value.tokens == _EXCHANGED  # type: ignore[attr-defined]
        assert _EXCHANGED.access not in str(caught.value) and _EXCHANGED.refresh not in str(caught.value)
        assert caught.value.__cause__ is failure
        if retryable is not None:
            assert caught.value.retryable is retryable  # type: ignore[attr-defined]
            assert caught.value.may_have_run is False  # type: ignore[attr-defined]
        assert _stored() is None
        assert events == []
        assert SurrealDBConnectionManager._identity_of(shared) is before

    async def test_an_orm_refusal_keeps_its_flags(self, exchange: Any, operation: str, store: bool) -> None:
        refusal = SurrealDbConnectionError("this client was closed")
        refusal.retryable, refusal.may_have_run = False, True
        exchange(_FakeShared(refusal), _FakeExchanger(_sdk.Tokens(_EXCHANGED.access, None)))

        with pytest.raises(SurrealDbConnectionError) as caught:
            await _sign(operation, store=store)

        assert (caught.value.retryable, caught.value.may_have_run) == (False, True)
        assert caught.value.tokens == AuthTokens(_EXCHANGED.access, None)

    async def test_a_refused_exchange_never_reaches_the_shared_client(self, exchange: Any, operation: str, store: bool) -> None:
        shared = _FakeShared()
        exchange(shared, _FakeExchanger(_sdk.ServerError("NotAllowed", "bad credentials")))

        with pytest.raises(SurrealDbAuthenticationError) as caught:
            await _sign(operation, store=store)

        assert caught.value.tokens is None
        assert shared.tokens == []
        assert _stored() is None

    async def test_an_exchange_without_an_access_token_is_refused(self, exchange: Any, operation: str, store: bool) -> None:
        shared = _FakeShared()
        exchange(shared, _FakeExchanger(_sdk.Tokens(None, None)))

        with pytest.raises(SurrealDbAuthenticationError, match="no access token"):
            await _sign(operation, store=store)

        assert shared.tokens == []


_EXCHANGE_TABLE = "res_exchange_user"
_EXCHANGE_ACCESS = "res_exchange_acct"
_EXCHANGE_USER = "res_exchange_viewer"
_EXCHANGE_PASSWORD = "s3cret-passphrase"
_EXCHANGE_SIGNUP = (
    f"SIGNUP ( CREATE {_EXCHANGE_TABLE} SET email = $email, pass = crypto::argon2::generate($pass) ) "
    f"SIGNIN ( SELECT * FROM {_EXCHANGE_TABLE} WHERE email = $email AND crypto::argon2::compare(pass, $pass) )"
)


async def _define_exchange_access(client: Any) -> bool:
    """Define the record access method of these tests, ``WITH REFRESH`` (1 h tokens) where the server parses it;
    whether it issues refresh tokens (SurrealDB 3.x/4.x; 2.x does not)."""
    await _client.query(client, f"REMOVE ACCESS IF EXISTS {_EXCHANGE_ACCESS} ON DATABASE;")
    head = f"DEFINE ACCESS {_EXCHANGE_ACCESS} ON DATABASE TYPE RECORD {_EXCHANGE_SIGNUP}"
    try:
        await _client.query(client, f"{head} WITH REFRESH DURATION FOR TOKEN 1h, FOR SESSION 12h, FOR GRANT 30d;")
        return True
    except Exception as exc:
        # Only a parse failure means the server has no refresh tokens: any other error is a real failure.
        message = str(exc).lower()
        if "bearer" not in message and "parse error" not in message:
            raise
    await _client.query(client, f"{head} DURATION FOR TOKEN 1h, FOR SESSION 12h;")
    return False


@contextlib.asynccontextmanager
async def _exchange_server(
    scheme: str, *, reconnect: bool | ReconnectPolicy = True, renew_access: bool = True
) -> AsyncIterator[tuple[CuttableProxy, Any, bool]]:
    """The default connection, as root, through a proxy: the proxy, this loop's shared client and whether the server
    issues refresh tokens. The access method, its table and a database viewer are removed afterwards."""
    async with CuttableProxy() as proxy:
        SurrealDBConnectionManager.set_connection(
            url=proxy.url(scheme),
            user="root",
            password="root",
            namespace="ns",
            database="db",
            reconnect=reconnect,
            renew_access=renew_access,
        )
        client = await SurrealDBConnectionManager.get_client()
        try:
            for statement in (
                f"REMOVE TABLE IF EXISTS {_EXCHANGE_TABLE};",
                f"DEFINE TABLE {_EXCHANGE_TABLE} SCHEMALESS PERMISSIONS FULL;",
                f"REMOVE USER IF EXISTS {_EXCHANGE_USER} ON DATABASE;",
                f"DEFINE USER {_EXCHANGE_USER} ON DATABASE PASSWORD '{_EXCHANGE_PASSWORD}' ROLES VIEWER;",
            ):
                await _client.query(client, statement)
            yield proxy, client, await _define_exchange_access(client)
        finally:
            await SurrealDBConnectionManager.unset_connection()
            async with orm_client(_EXCHANGE_TABLE) as root:
                for statement in (
                    f"REMOVE ACCESS IF EXISTS {_EXCHANGE_ACCESS} ON DATABASE;",
                    f"REMOVE USER IF EXISTS {_EXCHANGE_USER} ON DATABASE;",
                ):
                    with contextlib.suppress(Exception):
                        await _client.query(root, statement)
            await SurrealDBConnectionManager.unset_connection()


def _sdk_refresh_token(client: Any) -> str | None:
    """The refresh token the SDK client holds for its session: test-only private reads, pinned by
    ``tests/test_identity_sdk3.py::TestSdkTokenLayout``."""
    if isinstance(client, _sdk.SdkAsyncHttpConnection):
        return client._refresh_token  # type: ignore[no-any-return]
    return client._registry.root.refresh  # type: ignore[no-any-return]


def _clients_built(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The URLs of the SDK clients the manager builds from now on, in order."""
    built: list[str] = []
    build = connection_manager._new_sdk_client

    def counting(url: str, *, embedded: bool, **options: Any) -> Any:
        built.append(url)
        return build(url, embedded=embedded, **options)

    monkeypatch.setattr(connection_manager, "_new_sdk_client", counting)
    return built


def _identity_calls(monkeypatch: pytest.MonkeyPatch, client: Any) -> list[str]:
    """The ``signin``/``signup``/``authenticate`` calls made on *client* from now on, in order."""
    calls: list[str] = []
    for name in ("signin", "signup", "authenticate"):
        method = getattr(client, name)

        def recording(*args: Any, _name: str = name, _method: Any = method, **kwargs: Any) -> Any:
            calls.append(_name)
            return _method(*args, **kwargs)

        monkeypatch.setattr(client, name, recording)
    return calls


async def _exchange(shape: str, email: str, *, store: bool) -> AuthTokens:
    manager = SurrealDBConnectionManager
    record = {"email": email, "pass": _EXCHANGE_PASSWORD}
    if shape == "signup":
        return await manager.signup(access=_EXCHANGE_ACCESS, variables=record, store=store)
    if shape == "record":
        return await manager.signin(access=_EXCHANGE_ACCESS, variables=record, store=store)
    return await manager.signin(
        username=_EXCHANGE_USER, password=_EXCHANGE_PASSWORD, namespace="ns", database="db", store=store
    )


@pytest.mark.usefixtures("no_session")
@pytest.mark.parametrize("store", [True, False], ids=["store", "no-store"])
@pytest.mark.parametrize("shape", ["signup", "record", "system"])
@pytest.mark.parametrize("scheme", ["ws", "http"])
class TestSigninExchangeE2E:
    """AC-8: a ``signin()``/``signup()`` on a server URL runs on a connection of its own; the shared client takes the
    access token only, so its SDK holds no refresh token and renews nothing; the refresh token returned works once."""

    async def test_the_shared_client_holds_no_refresh_token(
        self, monkeypatch: pytest.MonkeyPatch, scheme: str, shape: str, store: bool
    ) -> None:
        async with _exchange_server(scheme) as (proxy, client, refreshable):
            email = f"{uuid4().hex}@example.test"
            if shape == "record":
                await SurrealDBConnectionManager.signup(
                    access=_EXCHANGE_ACCESS, variables={"email": email, "pass": _EXCHANGE_PASSWORD}, store=False
                )
                await SurrealDBConnectionManager.signin(username="root", password="root", store=False)
            events = _auth_events()
            connections = proxy.connections
            shared_log = len(proxy.log[0].requests)
            built = _clients_built(monkeypatch)
            on_shared = _identity_calls(monkeypatch, client)

            tokens = await _exchange(shape, email, store=store)

            assert await SurrealDBConnectionManager.get_client() is client
            assert built == [proxy.url(scheme)], "the exchange runs on one client of its own"
            assert on_shared == ["authenticate"]
            if scheme == "ws":
                assert proxy.connections == connections + 1
                assert proxy.log[-1].methods()[-1] == ("signup" if shape == "signup" else "signin")
                sent = proxy.log[0].methods()[shared_log:]
                assert "authenticate" in sent and not {"signin", "signup"} & set(sent)
                assert client._renewal is None
            assert _sdk_refresh_token(client) is None
            if shape == "system":
                assert tokens.refresh is None
                assert await _client.query(client, "RETURN $token.ID;") == _EXCHANGE_USER
            else:
                assert (tokens.refresh is not None) is refreshable
                auth = await _client.query(client, "RETURN $auth.id;")
                assert isinstance(auth, _sdk.RecordID) and auth.table_name == _EXCHANGE_TABLE
            assert _stored() == (tokens if store else None)
            assert events == ([tokens] if store else [])

            if tokens.refresh is not None:
                renewed = await SurrealDBConnectionManager.signin(access=_EXCHANGE_ACCESS, refresh=tokens.refresh)
                assert renewed.refresh is not None and renewed.refresh != tokens.refresh
                assert _sdk_refresh_token(client) is None
                with pytest.raises(SurrealDbAuthenticationError):
                    await SurrealDBConnectionManager.signin(access=_EXCHANGE_ACCESS, refresh=tokens.refresh)


# ==================== The guard of a shared WebSocket client (unit) ====================


#: The refusal text the guard of these tests installs.
_DROPPED = "This test connection dropped."


class _ScriptedWs(_sdk.SdkAsyncWsConnection):  # type: ignore[misc, valid-type]
    """A real SDK WebSocket client whose ``connect()`` is scripted and opens nothing; ``_request`` records what would
    be sent and answers it.

    It has no ``_reconnect_task`` attribute at all: nothing the guard does may depend on it.
    """

    def __init__(self) -> None:
        super().__init__(_UNREACHABLE, reconnect=False, streaming=False, renew_access=False, timeout=None)
        del self._reconnect_task
        self.connects = 0
        #: The task of each call of the original connect(), in order.
        self.connect_tasks: list[asyncio.Task[Any] | None] = []
        #: Whether the request was let through to the transport, at each call of the original connect().
        self.reached_at_connect: list[bool] = []
        #: What happens during the next calls of the original connect(), one per call.
        self.during_connect: list[Any] = []
        self.sent: list[Any] = []
        #: ``(method, first parameter, task, let through)`` of each request sent, in order.
        self.requests: list[tuple[str, Any, asyncio.Task[Any] | None, bool]] = []
        #: What the server answers to the identity confirmation: claims, a value, an exception to raise, a
        #: ``_ServerRefusal``, or a callable giving one of those (called when the request is sent).
        self.confirms: Any = None
        #: A coroutine function awaited before the identity confirmation is answered, when set.
        self.during_confirm: Any = None
        #: The access tokens the server refuses to authenticate with.
        self.refused: set[str] = set()
        #: What happens during the next ``authenticate`` requests, one per request, before the server answers.
        self.during_authenticate: list[Any] = []
        self.closed = False

    async def connect(self, url: str | None = None) -> None:
        self.connects += 1
        self.connect_tasks.append(asyncio.current_task())
        self.reached_at_connect.append(_client._reached_transport.get())
        if self.during_connect:
            self.during_connect.pop(0)()
        await asyncio.sleep(0)

    async def _request(self, message: Any, process: str, bypass: bool = False) -> dict[str, Any]:
        self.sent.append(message)
        method = str(getattr(message.method, "value", message.method))
        first = message.kwargs.get("query", message.kwargs.get("token"))
        self.requests.append((method, first, asyncio.current_task(), _client._reached_transport.get()))
        await asyncio.sleep(0)
        if method == "authenticate":
            if self.during_authenticate:
                self.during_authenticate.pop(0)()
            if first in self.refused:
                self.check_response_for_error(
                    {"error": {"code": -32000, "message": "There was a problem with authentication"}}, process
                )
            return {"result": None}
        if method == "query" and first == _client._CONFIRM_IDENTITY:
            if self.during_confirm is not None:
                await self.during_confirm()
            answer = self.confirms() if callable(self.confirms) else self.confirms
            if isinstance(answer, BaseException):
                raise answer
            if isinstance(answer, _ServerRefusal):
                return {"result": [{"status": "ERR", "result": "There was a problem with the database", "time": "1ms"}]}
            return {"result": [{"status": "OK", "result": answer, "time": "1ms"}]}
        return {"result": [{"status": "OK", "result": 1, "time": "1ms"}]}

    async def close(self) -> None:
        self.closed = True

    def data_requests(self) -> list[str]:
        """The method of each request sent that is not the identity confirmation."""
        return [method for method, first, _, _ in self.requests if first != _client._CONFIRM_IDENTITY]

    def confirmations(self) -> list[tuple[str, Any, asyncio.Task[Any] | None, bool]]:
        """The identity confirmations sent, in order."""
        return [request for request in self.requests if request[1] == _client._CONFIRM_IDENTITY]


class _ServerRefusal:
    """What ``_ScriptedWs.confirms`` holds for a server that answers the identity confirmation with an error."""


def _guarded(*, sdk_reconnect: bool = False) -> tuple[_ScriptedWs, Any]:
    """A scripted client with the manager's guard, connected."""
    client = _ScriptedWs()
    state = _client.guard(client, sdk_reconnect=sdk_reconnect, epoch=7, dropped=_DROPPED)
    assert state is not None
    client._set_status("connected", "3.3.5")
    return client, state


class TestGateUnit:
    """AC-23 (drop bullets): a shared WebSocket client whose connection will not be replayed refuses every request
    from the moment its reader stops, including a request that was already inside ``connect()``."""

    def test_a_drop_refuses_the_client_in_the_event_itself(self) -> None:
        client, state = _guarded()

        client._set_status("disconnected")  # what the SDK emits when the reader stops and nothing replays

        assert _client.is_retired(client)
        assert state.drops == 1

    async def test_a_request_after_a_drop_raises_the_retryable_drop_error_and_sends_nothing(self) -> None:
        client, _ = _guarded()
        client._set_status("disconnected")

        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client.query(client, "RETURN 1;")

        assert str(caught.value) == _DROPPED
        assert caught.value.retryable is True
        assert caught.value.may_have_run is False
        assert client.connects == 0 and client.sent == []

    async def test_a_request_inside_connect_at_a_drop_is_refused_before_anything_is_sent(self) -> None:
        client, _ = _guarded()
        client.during_connect.append(lambda: client._set_status("disconnected"))

        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client.query(client, "RETURN 1;")

        assert str(caught.value) == _DROPPED
        assert caught.value.retryable is True
        assert caught.value.may_have_run is False
        assert client.connects == 1, "the original connect() is not called a second time"
        assert client.sent == []

    async def test_a_request_without_a_drop_is_let_through(self) -> None:
        client, state = _guarded()

        assert await _client.query(client, "RETURN 1;") == 1

        assert client.connects == 1 and len(client.sent) == 1
        assert state.drops == 0 and not _client.is_retired(client)

    async def test_a_deliberate_retirement_keeps_its_reason(self) -> None:
        client, _ = _guarded()
        _client.refuse(client, "closed on purpose")

        client._set_status("disconnected")

        with pytest.raises(SurrealDbConnectionError) as caught:
            await client.connect()
        assert str(caught.value) == "closed on purpose"
        assert caught.value.retryable is False

    def test_with_the_sdk_reconnect_a_drop_it_replays_refuses_nothing(self) -> None:
        client, state = _guarded(sdk_reconnect=True)

        client._set_status("reconnecting")
        client._set_status("connected", "3.3.5")

        assert not _client.is_retired(client)
        assert (state.drops, state.generation) == (1, 1)

    def test_with_the_sdk_reconnect_a_reconnect_given_up_refuses_the_client(self) -> None:
        client, state = _guarded(sdk_reconnect=True)

        client._set_status("reconnecting")
        client._set_status("disconnected")

        assert _client.is_retired(client)
        assert (state.drops, state.generation) == (2, 1)

    @pytest.mark.parametrize("sdk_reconnect", [False, True])
    async def test_a_server_refusal_inside_connect_is_raised_as_the_server_gave_it(self, sdk_reconnect: bool) -> None:
        """The configured credentials refused when the client connects: the SDK closes the client, and the request
        gets the server's answer, not the refusal of a dropped client (a server that answered is not retried)."""
        client, _ = _guarded(sdk_reconnect=sdk_reconnect)
        refusal = _sdk.parse_rpc_error({"code": -32000, "message": "There was a problem with authentication"})

        def refused() -> None:
            client._set_status("disconnected")
            raise refusal

        client.during_connect.append(refused)

        with pytest.raises(_sdk.ServerError) as caught:
            await client.connect()

        assert caught.value is refusal
        assert _client.is_retired(client)

    async def test_a_reconnect_given_up_while_a_request_waits_raises_the_refusal(self) -> None:
        client, _ = _guarded(sdk_reconnect=True)

        def given_up() -> None:
            client._set_status("reconnecting")
            client._set_status("disconnected")
            raise _sdk.ConnectionUnavailableError("the connection dropped and could not be re-established")

        client.during_connect.append(given_up)

        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client.query(client, "RETURN 1;")

        assert str(caught.value) == _DROPPED
        assert caught.value.retryable is True and caught.value.may_have_run is False
        assert client.sent == []

    def test_with_the_sdk_reconnect_a_closed_client_refuses_its_requests(self) -> None:
        """Nothing replays a client that was closed: a request on it must not open a socket the ORM did not set up."""
        client, state = _guarded(sdk_reconnect=True)

        client._set_status("disconnected")

        assert _client.is_retired(client)
        assert (state.drops, state.generation) == (1, 0)

    async def test_a_reconnect_during_connect_makes_the_request_wait_for_it_again(self) -> None:
        client, state = _guarded(sdk_reconnect=True)
        _client.note_identity(client, resilience.IdentityStamp.new("f", True, "configured"), ("configured", "root"))
        client.confirms = {"ID": "root", "iss": "SurrealDB", "exp": 2, "iat": 1, "nbf": 1, "jti": "j"}
        client.during_connect.append(lambda: client._set_status("reconnecting"))
        task = asyncio.current_task()

        await client.connect()

        assert client.connect_tasks.count(task) == 2, "the request waits for the reconnect before it is let through"
        assert state.drops == 1

    def test_the_observers_see_each_event_after_the_guard_handled_it(self) -> None:
        client, state = _guarded()
        seen: list[tuple[str, bool]] = []
        state.observers.append(lambda event: seen.append((event, _client.is_retired(client))))
        state.observers.append(lambda event: 1 / 0)  # an observer that raises breaks nothing

        client._set_status("disconnected")

        assert seen == [("disconnected", True)]

    def test_the_guard_does_not_keep_its_client_alive(self) -> None:
        client, state = _guarded()
        held = weakref.ref(client)

        del client
        gc.collect()

        assert held() is None
        assert state._client() is None

    def test_only_an_sdk_websocket_client_gets_a_guard(self) -> None:
        http = _sdk.AsyncSurreal("http://127.0.0.1:9", reconnect=False, renew_access=False, timeout=1.0)
        for other in (object(), _OpenedLike(), http):
            assert _client.guard(other, sdk_reconnect=False, epoch=0, dropped=_DROPPED) is None
            assert "_orm_guard" not in getattr(other, "__dict__", {})
        state = _client.track(http, epoch=4)
        assert state is not None and _client.state_of(http) is state and state.epoch == 4
        assert _client.track(_ScriptedWs(), epoch=0) is None
        assert _client.state_of(object()) is None


# ==================== The identity check after a reconnect (unit) ====================


#: Record users A and B of one access method, as SurrealDB issues their tokens; A's token renewed.
_A = _record_token(ID="user:alice")
_A_RENEWED = _record_token(ID="user:alice", exp=9000, iat=8000, nbf=8000, jti="second")
_B = _record_token(ID="user:bob")


def _claims(**identity: Any) -> dict[str, Any]:
    """What ``RETURN $token`` answers for a token of *identity*: its claims, the token's own included."""
    return {**identity, "iss": "SurrealDB", "exp": 4000, "iat": 3000, "nbf": 3000, "jti": "answered"}


_A_CLAIMS = _claims(**{**_RECORD, "ID": "user:alice"})
_B_CLAIMS = _claims(**{**_RECORD, "ID": "user:bob"})
_OWNER_CLAIMS = _claims(ID="owner")


@pytest_asyncio.fixture(loop_scope="function")
async def scripted(unset_default: None, no_session: None) -> AsyncIterator[None]:
    """The default connection set to an address nothing listens on, for clients that only talk to a script."""
    SurrealDBConnectionManager.set_connection(_UNREACHABLE, "owner", "pw", "ns", "db")
    yield


def _shared(kind: resilience.StampKind, access: str | None = None) -> tuple[_ScriptedWs, Any]:
    """A scripted client published as this loop's shared client of the default connection, guarded with the SDK's
    reconnect on and stamped with *kind* (the stored session set to *access* for ``"stored"``)."""
    manager = SurrealDBConnectionManager
    default = default_connection_class()
    client = _ScriptedWs()
    state = _client.guard(
        client,
        sdk_reconnect=True,
        epoch=default._settings_epoch(),
        dropped=connection_manager._DROPPED_TEXT,
        owner=default,
    )
    assert state is not None
    client._set_status("connected", "3.3.5")
    vars(default)[_P + "clients"][asyncio.get_running_loop()] = client
    if kind == "stored":
        assert access is not None
        manager._set_stored(AuthTokens(access, None))
    manager._stamp_identity(client, replayable=kind != "unstored", kind=kind, access=access)
    return client, state


def _cached() -> Any:
    """This loop's client in the default connection's cache, or ``None``."""
    return vars(default_connection_class())[_P + "clients"].get(asyncio.get_running_loop())


def _noted(client: _ScriptedWs, token: str | None) -> None:
    """The SDK notes *token* (``None``: a sign-out) as the client's own session identity, in the running task."""
    client._emit("auth", None if token is None else _sdk.Tokens(access=token, refresh=None), None)


def _lost_identity_text() -> str:
    return str(SurrealDBConnectionManager._lost_identity_error("default"))


@pytest.mark.usefixtures("scripted")
class TestPostReconnectCheckUnit:
    """AC-23: after a reconnect, a shared WebSocket client lets no request through before the identity the manager
    put on it was confirmed — by what the SDK noted during the reconnect, then by the server. One check per reconnect,
    in its own task."""

    async def test_a_request_is_let_through_only_after_the_reconnect_and_the_identity_check(self) -> None:
        client, state = _shared("configured")
        client.confirms = _OWNER_CLAIMS
        client.during_connect.append(lambda: client._set_status("reconnecting"))
        task = asyncio.current_task()

        assert await _client.query(client, "RETURN 1;") == 1

        mine = [reached for at, reached in zip(client.connect_tasks, client.reached_at_connect, strict=True) if at is task]
        assert mine == [False, False], "connect() is called again once the reconnect started, nothing let through yet"
        [confirmation] = client.confirmations()
        assert confirmation[2] is not task, "the check runs in its own task"
        assert client.requests[-1] == ("query", "RETURN 1;", task, True)
        assert state.checked == state.generation == 1

    async def test_one_check_serves_every_request_of_a_reconnect(self) -> None:
        client, state = _shared("configured")
        client.confirms = _OWNER_CLAIMS
        client._set_status("reconnecting")

        assert await asyncio.gather(*(_client.query(client, "RETURN 1;") for _ in range(3))) == [1, 1, 1]

        [confirmation] = client.confirmations()
        requesters = {at for _, first, at, _ in client.requests if first == "RETURN 1;"}
        assert len(requesters) == 3 and confirmation[2] not in requesters
        assert state.checked == 1

    async def test_a_cancelled_request_does_not_cancel_the_check(self) -> None:
        client, state = _shared("configured")
        answer = asyncio.Event()
        confirmed: list[Any] = []

        async def held() -> None:
            await answer.wait()

        client.confirms = lambda: confirmed.append(1) or _OWNER_CLAIMS
        client.during_confirm = held
        client._set_status("reconnecting")
        waiting = asyncio.ensure_future(_client.query(client, "RETURN 1;"))
        async with asyncio.timeout(5):
            while not client.confirmations():
                await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        answer.set()
        assert await asyncio.wait_for(_client.query(client, "RETURN 1;"), 5) == 1

        assert len(client.confirmations()) == 1 and state.checked == 1

    @pytest.mark.parametrize("noted", [_B, None], ids=["another-identity", "signed-out"])
    async def test_an_identity_noted_during_the_reconnect_puts_the_stored_session_back_first(self, noted: str | None) -> None:
        """Whichever task the SDK notes it from."""
        client, state = _shared("stored", _A)

        def drop_then_note() -> None:
            client._set_status("reconnecting")
            _noted(client, noted)

        client.during_connect.append(drop_then_note)

        assert await _client.query(client, "RETURN 1;") == 1

        assert [(method, first) for method, first, _, _ in client.requests] == [("authenticate", _A), ("query", "RETURN 1;")]
        assert not _client.is_retired(client) and _cached() is client
        assert _stored() == AuthTokens(_A, None)
        assert state.kind == "stored" and state.checked == 1

    @pytest.mark.parametrize("noted", [_B, None], ids=["another-identity", "signed-out"])
    async def test_an_identity_noted_during_the_reconnect_loses_an_unstored_identity(self, noted: str | None) -> None:
        client, _ = _shared("unstored", _A)

        def drop_then_note() -> None:
            client._set_status("reconnecting")
            _noted(client, noted)

        client.during_connect.append(drop_then_note)

        with pytest.raises(SurrealDbAuthenticationError) as caught:
            await _client.query(client, "RETURN 1;")

        assert str(caught.value) == _lost_identity_text()
        assert client.requests == [], "nothing is sent: the loss is known before the server is asked"
        assert _client.is_retired(client) and _cached() is None
        with pytest.raises(SurrealDbAuthenticationError) as later:
            await SurrealDBConnectionManager.get_client()
        assert str(later.value) == _lost_identity_text()

    async def test_a_renewed_token_of_the_stamped_identity_is_not_a_loss(self) -> None:
        client, _ = _shared("unstored", _A)
        client.confirms = _A_CLAIMS

        def drop_then_renew() -> None:
            client._set_status("reconnecting")
            _noted(client, _A_RENEWED)

        client.during_connect.append(drop_then_renew)

        assert await _client.query(client, "RETURN 1;") == 1

        assert client.data_requests() == ["query"] and len(client.confirmations()) == 1
        assert not _client.is_retired(client)

    @pytest.mark.parametrize(
        "answer",
        [_B_CLAIMS, None, "not-a-dict", _ServerRefusal()],
        ids=["another-identity", "none", "not-a-dict", "server-error"],
    )
    @pytest.mark.parametrize("kind", ["stored", "unstored", "configured"])
    async def test_an_identity_the_server_does_not_confirm_is_lost_by_kind(self, kind: Any, answer: Any) -> None:
        client, _ = _shared(kind, None if kind == "configured" else _A)
        client.confirms = answer
        client._set_status("reconnecting")

        if kind == "stored":
            assert await _client.query(client, "RETURN 1;") == 1
            assert [(method, first) for method, first, _, _ in client.requests] == [
                ("query", _client._CONFIRM_IDENTITY),
                ("authenticate", _A),
                ("query", "RETURN 1;"),
            ]
            assert not _client.is_retired(client) and _cached() is client
            return
        if kind == "unstored":
            with pytest.raises(SurrealDbAuthenticationError) as lost:
                await _client.query(client, "RETURN 1;")
            assert str(lost.value) == _lost_identity_text()
        else:
            with pytest.raises(SurrealDbConnectionError) as dropped:
                await _client.query(client, "RETURN 1;")
            assert str(dropped.value) == connection_manager._DROPPED_TEXT
            assert dropped.value.retryable is True and dropped.value.may_have_run is False
        assert client.data_requests() == []
        assert _client.is_retired(client) and _cached() is None

    @pytest.mark.parametrize(
        ("kind", "answer"), [("stored", _A_CLAIMS), ("unstored", _A_CLAIMS), ("configured", _OWNER_CLAIMS)]
    )
    async def test_an_identity_the_server_confirms_passes_after_one_query(self, kind: Any, answer: Any) -> None:
        client, state = _shared(kind, None if kind == "configured" else _A)
        stamp = state.stamp
        client.confirms = answer
        client._set_status("reconnecting")

        assert await _client.query(client, "RETURN 1;") == 1

        assert [first for _, first, _, _ in client.requests] == [_client._CONFIRM_IDENTITY, "RETURN 1;"]
        assert state.stamp == stamp and not _client.is_retired(client)

    async def test_the_configured_identity_is_confirmed_only_without_a_session_scope(self) -> None:
        client, _ = _shared("configured")
        client.confirms = _claims(ID="owner", NS="ns", DB="db")
        client._set_status("reconnecting")

        with pytest.raises(SurrealDbConnectionError):
            await _client.query(client, "RETURN 1;")
        assert client.data_requests() == []

    async def test_a_connection_failure_during_the_check_decides_nothing(self) -> None:
        client, state = _shared("unstored", _A)
        answers: list[Any] = []

        def confirm() -> Any:
            answers.append(1)
            if len(answers) == 1:
                client._set_status("connected", "3.3.5")
                client._set_status("reconnecting")  # the connection drops again while the check waits
                return _sdk.ConnectionUnavailableError("the connection dropped")
            return _A_CLAIMS

        client.confirms = confirm
        client._set_status("reconnecting")

        assert await _client.query(client, "RETURN 1;") == 1

        assert len(client.confirmations()) == 2
        assert state.checked == state.generation == 2
        assert not _client.is_retired(client)

    async def test_the_orms_own_identity_stamped_in_the_same_step_is_not_a_loss(self) -> None:
        """A ``signin(store=False)`` answered as the connection drops: its identity is noted and stamped in one
        step."""
        client, _ = _shared("configured")
        client.confirms = _B_CLAIMS

        def drop_then_own_signin() -> None:
            client._set_status("reconnecting")
            _noted(client, _B)
            SurrealDBConnectionManager._stamp_identity(client, replayable=False, kind="unstored", access=_B)

        client.during_connect.append(drop_then_own_signin)

        assert await _client.query(client, "RETURN 1;") == 1

        assert [method for method, _, _, _ in client.requests] == ["query", "query"]
        assert not _client.is_retired(client)

    async def test_a_stamp_made_while_the_check_runs_makes_it_start_over(self) -> None:
        client, _ = _shared("unstored", _A)
        answers: list[Any] = []

        def confirm() -> Any:
            answers.append(1)
            if len(answers) == 1:
                SurrealDBConnectionManager._stamp_identity(client, replayable=False, kind="unstored", access=_B)
                return _A_CLAIMS  # what the session was before the new stamp
            return _B_CLAIMS

        client.confirms = confirm
        client._set_status("reconnecting")

        assert await _client.query(client, "RETURN 1;") == 1

        assert len(client.confirmations()) == 2
        assert not _client.is_retired(client)

    @pytest.mark.parametrize("change", ["clear_session", "settings"])
    async def test_a_client_whose_identity_or_settings_are_no_longer_the_connections_is_replaced(self, change: str) -> None:
        client, _ = _shared("stored", _A)
        if change == "clear_session":
            SurrealDBConnectionManager.clear_session()
        else:
            SurrealDBConnectionManager._bump_settings_epoch()
        client._set_status("reconnecting")

        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client.query(client, "RETURN 1;")

        assert str(caught.value) == connection_manager._DROPPED_TEXT
        assert caught.value.retryable is True and caught.value.may_have_run is False
        assert client.requests == []
        assert _client.is_retired(client) and _cached() is None

    async def test_a_refused_stored_session_is_forgotten(self) -> None:
        client, _ = _shared("stored", _A)
        client.refused.add(_A)
        client._set_status("reconnecting")
        _noted(client, None)

        with pytest.raises(SurrealDbAuthenticationError) as caught:
            await _client.query(client, "RETURN 1;")

        assert "stored session was refused" in str(caught.value)
        assert client.data_requests() == ["authenticate"]
        assert _stored() is None
        assert _client.is_retired(client) and _cached() is None

    async def test_a_confirmed_reconnect_starts_a_new_cache_scope(self) -> None:
        client, state = _shared("configured")
        stamp, scope = state.stamp, SurrealDBConnectionManager._cache_scope(client)
        client.confirms = _OWNER_CLAIMS
        client._set_status("reconnecting")

        await _client.query(client, "RETURN 1;")

        assert SurrealDBConnectionManager._cache_scope(client) not in (None, scope)
        assert state.stamp == stamp, "the stamp, its fingerprint and its serial stay"

    async def test_a_request_after_a_decided_loss_raises_the_same_outcome(self) -> None:
        client, state = _shared("unstored", _A)
        client.confirms = _B_CLAIMS
        client._set_status("reconnecting")
        with pytest.raises(SurrealDbAuthenticationError):
            await _client.query(client, "RETURN 1;")

        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client.query(client, "RETURN 1;")

        assert str(caught.value) == connection_manager._DROPPED_TEXT, "the discarded client refuses"
        assert client.data_requests() == []


#: Tokens of the scripted connection's configured user (``owner``): a first one, and one the SDK renewed.
_OWNER = _jwt(ID="owner", iss="SurrealDB", exp=2000, iat=1000, nbf=1000, jti="first")
_OWNER_RENEWED = _jwt(ID="owner", iss="SurrealDB", exp=9000, iat=8000, nbf=8000, jti="second")


@pytest.mark.usefixtures("scripted")
class TestNotedIdentityUnit:
    """I1 outside a reconnect: an identity the SDK notes on a shared WebSocket client that the manager did not put on
    it is decided before the next request, as after a reconnect; the configured credentials never sign in a client
    that carries, or is being given, another identity."""

    @pytest.mark.parametrize("noted", [_OWNER, _B, None], ids=["configured", "another-identity", "signed-out"])
    async def test_the_stored_session_is_put_back_before_the_next_request(self, noted: str | None) -> None:
        client, state = _shared("stored", _A)
        _noted(client, noted)

        assert await _client.query(client, "RETURN 1;") == 1

        assert [(method, first) for method, first, _, _ in client.requests] == [("authenticate", _A), ("query", "RETURN 1;")]
        assert not _client.is_retired(client) and _cached() is client
        assert state.kind == "stored" and (state.checked, state.checked_noted) == (0, 1)
        assert _client.generation(client) == 0, "not a reconnect: an open transaction is not ended"

    async def test_an_unstored_identity_is_lost_before_the_next_request(self) -> None:
        client, _ = _shared("unstored", _A)
        _noted(client, _OWNER)

        with pytest.raises(SurrealDbAuthenticationError) as caught:
            await _client.query(client, "RETURN 1;")

        assert str(caught.value) == _lost_identity_text()
        assert client.requests == []
        assert _client.is_retired(client) and _cached() is None

    @pytest.mark.parametrize(
        ("kind", "noted"), [("configured", _OWNER_RENEWED), ("stored", _A_RENEWED), ("unstored", _A_RENEWED)]
    )
    async def test_the_identity_the_client_carries_noted_again_asks_nothing(self, kind: Any, noted: str) -> None:
        client, state = _shared(kind, None if kind == "configured" else _A)
        _noted(client, noted)

        assert await _client.query(client, "RETURN 1;") == 1

        assert [first for _, first, _, _ in client.requests] == ["RETURN 1;"]
        assert state.noted == 0

    @pytest.mark.parametrize("store", [True, False], ids=["store", "no-store"])
    async def test_an_identity_noted_during_the_managers_identity_call_is_decided_before_the_next_request(
        self, store: bool
    ) -> None:
        client, _ = _shared("configured")
        client.during_authenticate.append(lambda: _noted(client, _OWNER_RENEWED))

        await SurrealDBConnectionManager.authenticate(_A, store=store)

        if store:
            assert await _client.query(client, "RETURN 1;") == 1
            assert [(method, first) for method, first, _, _ in client.requests] == [
                ("authenticate", _A),
                ("authenticate", _A),
                ("query", "RETURN 1;"),
            ]
            assert _cached() is client
            return
        with pytest.raises(SurrealDbAuthenticationError) as caught:
            await _client.query(client, "RETURN 1;")
        assert str(caught.value) == _lost_identity_text()
        assert client.data_requests() == ["authenticate"]

    async def test_the_identity_an_identity_call_sets_is_its_own(self) -> None:
        client, state = _shared("configured")

        await SurrealDBConnectionManager.authenticate(_A, store=False)
        assert await _client.query(client, "RETURN 1;") == 1

        assert [first for _, first, _, _ in client.requests] == [_A, "RETURN 1;"]
        assert state.noted == 0

    async def test_an_identity_call_on_another_session_claims_nothing(self) -> None:
        client, state = _shared("stored", _A)
        session = uuid4()

        await client.authenticate(_B, session)
        await client.authenticate(_B, session_id=session)
        await client.invalidate(session)

        assert state.noted == 0 and state._claims == []

    async def test_a_check_that_decided_lets_the_next_request_through(self) -> None:
        client, state = _shared("stored", _A)
        _noted(client, _OWNER)
        await _client.query(client, "RETURN 1;")

        assert await _client.query(client, "RETURN 2;") == 1

        assert [first for _, first, _, _ in client.requests] == [_A, "RETURN 1;", "RETURN 2;"]
        assert not state.due()

    async def test_the_configured_credentials_are_declined_while_the_client_carries_a_session(self) -> None:
        configured, configured_state = _shared("configured")
        assert not configured_state.declines_configured()
        with configured_state.claim(None):
            assert configured_state.declines_configured(), "an identity call in progress"
        assert not configured_state.declines_configured()

        for kind in ("stored", "unstored"):
            client, state = _shared(kind, _A)
            assert state.declines_configured()
            client._set_status("reconnecting")
            assert not state.declines_configured(), "a reconnect is never declined: its check follows it"
            client._set_status("connected", "3.3.5")
            assert state.declines_configured()

    async def test_a_declined_sign_in_is_not_announced(self) -> None:
        client, _ = _shared("stored", _A)
        errors: list[Any] = []
        SurrealDBConnectionManager.on("error", errors.append)

        client._emit("error", _client.configured_signin_declined())
        client._emit("error", _sdk.ConnectionUnavailableError("the connection dropped"))

        assert [type(error) for error in errors] == [SurrealDbConnectionError]

    @pytest.mark.parametrize("held", [_OWNER, _B, None], ids=["configured", "another-identity", "none"])
    async def test_an_http_client_holding_the_configured_token_sends_nothing_without_its_owner(self, held: str | None) -> None:
        """Only the configured identity's token is put right; any other token is the application's own."""
        client = _http_client()
        state = _client.track(client, epoch=1, user="owner")
        assert state is not None
        _client.note_identity(
            client, resilience.IdentityStamp.new("fp", True, "stored"), resilience.key_hash(resilience.identity_key(_A))
        )
        client.token = held
        sent: list[Any] = []

        async def op(c: Any) -> Any:
            sent.append(c)
            return 1

        if held != _OWNER:
            assert await _client._sdk_call(client, op) == 1
            assert await _client._sdk_call(client, op) == 1
            assert sent == [client, client]
            return
        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client._sdk_call(client, op)
        assert caught.value.retryable is True and caught.value.may_have_run is False
        assert sent == []

    async def test_the_configured_credentials_decline_when_their_guard_says_so(self) -> None:
        declined = [False]
        provider = connection_manager._configured_provider("owner", "pw", declines=lambda: declined[0])

        assert await provider() == {"username": "owner", "password": "pw"}
        declined[0] = True
        with pytest.raises(SurrealDbConnectionError) as caught:
            await provider()
        assert type(caught.value) is SurrealDbConnectionError and _client.is_declined(caught.value)
        assert caught.value.retryable is True and caught.value.may_have_run is False

    async def test_the_configured_credentials_of_an_http_client_decline_while_it_carries_a_session(self) -> None:
        client = _http_client()
        state = _client.track(client, epoch=1, user="owner")
        assert state is not None
        assert not state.declines_configured()

        with state.claim(None):
            assert not state.declines_configured(), "the identity call's own task"

            async def elsewhere() -> bool:
                return state.declines_configured()

            assert await asyncio.create_task(elsewhere()), "an identity call in progress in another task"
        assert not state.declines_configured()

        for kind, expected in (("stored", True), ("unstored", True), ("configured", False)):
            _client.note_identity(client, resilience.IdentityStamp.new("fp", True, kind), ("configured", "owner"))
            assert state.declines_configured() is expected, kind

    async def test_the_identity_calls_of_an_http_client_claim_while_they_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _http_client()
        state = _client.track(client, epoch=1, user="owner")
        assert state is not None
        seen: list[Any] = []

        async def recorded(self: Any, *args: Any) -> None:
            seen.append((list(state._claims), list(state._claimants)))

        for name in ("authenticate", "invalidate", "signin", "signup"):
            monkeypatch.setattr(type(client), name, recorded)
        await client.authenticate(_A)
        await client.invalidate()
        await client.signin({"user": "u"})
        await client.signup({"user": "u"})

        task = asyncio.current_task()
        key = resilience.key_hash(resilience.identity_key(_A))
        assert seen == [([key], [task]), ([None], [task]), ([_client._ANY_IDENTITY], [task]), ([_client._ANY_IDENTITY], [task])]
        assert state._claims == [] and state._claimants == []


@pytest.mark.usefixtures("scripted")
class TestStampStepUnit:
    """The manager stamps a guarded client in the same step as the identity call that changed it: the guard never
    sees the ORM's own new identity next to an older stamp."""

    @pytest.mark.parametrize("store", [True, False])
    async def test_authenticate_stamps_in_the_step_its_call_returns(self, store: bool) -> None:
        client, state = _shared("configured")
        at_next_step: list[Any] = []
        original = client.authenticate

        async def authenticate(token: str, session_id: Any = None) -> None:
            await original(token, session_id)
            asyncio.get_running_loop().call_soon(lambda: at_next_step.append(state.stamp))

        client.authenticate = authenticate

        await SurrealDBConnectionManager.authenticate(_A, store=store)
        await asyncio.sleep(0)

        assert at_next_step[0] is state.stamp
        assert at_next_step[0].kind == ("stored" if store else "unstored")


class _OpenedLike:
    """An object with the shape of a client and nothing of the SDK's."""

    async def connect(self, url: str | None = None) -> None:
        pass


class TestClientStateUnit:
    """The manager records on a shared client's state what it put on the client, when it stamps it."""

    def test_a_configured_stamp_expects_the_configured_user(self, unset_default: None) -> None:
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "owner", "pw", "ns", "db")
        client, state = _guarded()

        SurrealDBConnectionManager._stamp_identity(client, replayable=True, kind="configured")

        assert state.kind == "configured"
        assert state.stamp == SurrealDBConnectionManager._identity_of(client)
        assert state.expected == ("configured", "owner")
        assert state.epoch == 7

    def test_a_session_stamp_expects_the_identity_key_of_its_token(self, unset_default: None) -> None:
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "owner", "pw", "ns", "db")
        client, state = _guarded()
        token = _record_token()

        SurrealDBConnectionManager._stamp_identity(client, replayable=False, kind="unstored", access=token)

        assert state.kind == "unstored"
        assert state.expected == resilience.key_hash(resilience.identity_key(token))
        assert token not in repr(vars(state)), "the state keeps a hash, never the token"


class TestReplacingUnit:
    """``_connect_for_loop(replacing=)``: an open that fails leaves the client it was to replace cached; the
    previous client of an invalidate() or a replacement is closed once idle."""

    async def test_a_failed_open_leaves_the_replaced_client_cached(
        self, monkeypatch: pytest.MonkeyPatch, unset_default: None
    ) -> None:
        SurrealDBConnectionManager.set_connection(_UNREACHABLE, "root", "root", "ns", "db")
        default = default_connection_class()
        clients = vars(default)[_P + "clients"]
        loop = asyncio.get_running_loop()
        kept, _ = _guarded()
        clients[loop] = kept

        async def refused(**_: Any) -> Any:
            raise SurrealDbConnectionError("Can't connect to the database.")

        monkeypatch.setattr(default, "_open_client", refused)
        with pytest.raises(SurrealDbConnectionError):
            await default._connect_for_loop(loop, replacing=kept)

        assert clients.get(loop) is kept and not _client.is_retired(kept)

        with pytest.raises(SurrealDbConnectionError):
            await default._connect_for_loop(loop)
        assert loop not in clients and _client.is_retired(kept), "without replacing, the stale client is retired"

    async def test_the_previous_client_is_retired_once_idle(self) -> None:
        client, _ = _guarded()
        _client._count(client, 1)  # a request in progress
        retiring = asyncio.ensure_future(connection_manager._retire_when_idle(client, "replaced"))
        await asyncio.sleep(0.1)
        assert not _client.is_retired(client) and not client.closed

        _client._count(client, -1)
        await asyncio.wait_for(retiring, 2)

        assert _client.is_retired(client) and client.closed

    async def test_the_previous_client_is_retired_after_the_drain_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(SurrealDBConnectionManager, "_reconnect_drain_timeout", 0.05)
        client, _ = _guarded()
        _client._count(client, 1)
        try:
            await asyncio.wait_for(connection_manager._retire_when_idle(client, "replaced"), 2)
        finally:
            _client._count(client, -1)

        assert _client.is_retired(client) and client.closed

    async def test_the_previous_client_waits_for_a_transaction_another_task_holds(self) -> None:
        client, _ = _guarded()
        opened = asyncio.Event()
        done = asyncio.Event()
        transaction = _FakeTransaction()

        async def holder() -> None:
            _client.open_transaction(client, transaction)
            opened.set()
            await done.wait()
            _client.close_transaction(client, transaction)

        holding = asyncio.ensure_future(holder())
        await asyncio.wait_for(opened.wait(), 2)
        retiring = asyncio.ensure_future(connection_manager._retire_when_idle(client, "replaced"))
        await asyncio.sleep(0.1)
        assert not _client.is_retired(client) and not client.closed

        done.set()
        await asyncio.wait_for(asyncio.gather(holding, retiring), 2)

        assert _client.is_retired(client) and client.closed

    async def test_a_transaction_of_the_calling_task_is_not_waited_for(self) -> None:
        client, _ = _guarded()
        transaction = _FakeTransaction()
        _client.open_transaction(client, transaction)
        try:
            await asyncio.wait_for(connection_manager._retire_when_idle(client, "replaced", caller=asyncio.current_task()), 2)
        finally:
            _client.close_transaction(client, transaction)

        assert _client.is_retired(client) and client.closed

    async def test_a_background_retirement_does_not_wait_for_the_spawning_task_s_transaction(self) -> None:
        client, _ = _guarded()
        transaction = _FakeTransaction()
        _client.open_transaction(client, transaction)
        try:
            connection_manager._spawn_retire_when_idle(client, "replaced")
            async with asyncio.timeout(2):
                while not client.closed:
                    await asyncio.sleep(0.01)
        finally:
            _client.close_transaction(client, transaction)

        assert _client.is_retired(client)

    async def test_an_open_transaction_is_cut_after_the_drain_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(SurrealDBConnectionManager, "_reconnect_drain_timeout", 0.05)
        client, _ = _guarded()
        transaction = _FakeTransaction()

        async def holder() -> None:
            _client.open_transaction(client, transaction)

        await asyncio.ensure_future(holder())  # opened by another task, never closed
        try:
            await asyncio.wait_for(connection_manager._retire_when_idle(client, "replaced"), 2)
        finally:
            _client.close_transaction(client, transaction)

        assert _client.is_retired(client) and client.closed


class _FakeTransaction:
    """Stands for an interactive transaction registered on a client (only its identity is used)."""


# ==================== invalidate() replaces the client (E2E) ====================


async def _signup_stored() -> AuthTokens:
    """A new record user of the exchange access method, signed up with ``store=True``."""
    email = f"{uuid4().hex}@example.test"
    return await SurrealDBConnectionManager.signup(
        access=_EXCHANGE_ACCESS, variables={"email": email, "pass": _EXCHANGE_PASSWORD}
    )


async def _refused_by_invalidate(client: Any) -> None:
    """*client* refuses a request with the not-retryable closed text of ``invalidate()``."""
    with pytest.raises(SurrealDbConnectionError) as caught:
        await _client.query(client, "RETURN 1;")
    assert str(caught.value) == connection_manager._closed_text("invalidate()")
    assert caught.value.retryable is False


@pytest.mark.usefixtures("no_session")
class TestInvalidateE2E:
    """``invalidate()`` on a server URL gives this event loop a new client at the configured identity; the previous
    one refuses every request (AC-6, AC-29)."""

    @pytest.mark.parametrize("scheme", ["ws", "http"])
    async def test_invalidate_publishes_a_new_client_at_the_configured_identity(self, scheme: str) -> None:
        async with _exchange_server(scheme) as (_proxy, client, _refreshable):
            await _signup_stored()
            events = _auth_events()

            await SurrealDBConnectionManager.invalidate()

            fresh = await SurrealDBConnectionManager.get_client()
            assert fresh is not client
            assert SurrealDBConnectionManager.get_session_token() is None
            assert events == [None]
            assert await _client.query(fresh, "RETURN [$auth.id, session::ns(), session::db()];") == [None, "ns", "db"]
            if scheme == "ws":
                # An HTTP client holds no socket and is not refused (documented).
                await _refused_by_invalidate(client)

    async def test_an_interactive_transaction_on_the_previous_client_fails_at_its_next_statement(self) -> None:
        async with _exchange_server("ws") as (_proxy, client, _refreshable):
            if not client.is_feature_supported(_sdk.Features.TRANSACTIONS):
                pytest.skip("interactive transactions need SurrealDB 3.x or 4.x")
            transaction = SurrealDBConnectionManager.transaction()
            tx = await transaction.__aenter__()
            try:
                assert tx.is_interactive
                await tx.add("RETURN 1;")

                await SurrealDBConnectionManager.invalidate()

                with pytest.raises(SurrealDbConnectionError) as caught:
                    await tx.add("RETURN 2;")
                assert caught.value.retryable is False
            finally:
                with contextlib.suppress(Exception):
                    await transaction.__aexit__(None, None, None)

    @pytest.mark.parametrize("scheme", ["ws", "http"])
    async def test_a_wrong_configured_password_still_fails_the_open(self, scheme: str) -> None:
        async with CuttableProxy() as proxy:
            SurrealDBConnectionManager.set_connection(proxy.url(scheme), "root", "not-the-password", "ns", "db")
            try:
                with pytest.raises(SurrealDbConnectionError) as caught:
                    await SurrealDBConnectionManager.get_client()
            finally:
                await SurrealDBConnectionManager.unset_connection()

        assert str(caught.value) == "Can't connect to the database."
        assert caught.value.retryable is False

    @pytest.mark.parametrize("scheme", ["ws", "http"])
    async def test_invalidate_with_the_configured_credentials_refused_raises_an_authentication_error(self, scheme: str) -> None:
        """AC-29: the v0.50.0 class, the open's error as the cause; the next call opens a client once it is fixed."""
        async with _exchange_server(scheme) as (_proxy, client, _refreshable):
            await _signup_stored()
            await SurrealDBConnectionManager.set_password("not-the-password")

            with pytest.raises(SurrealDbAuthenticationError) as caught:
                await SurrealDBConnectionManager.invalidate()

            assert str(caught.value).startswith("Authentication failed during invalidate (restoring the configured identity)")
            assert isinstance(caught.value.__cause__, SurrealDbConnectionError)
            assert caught.value.__cause__.retryable is False
            assert SurrealDBConnectionManager.get_session_token() is None
            if scheme == "ws":
                await _refused_by_invalidate(client)

            await SurrealDBConnectionManager.set_password("root")
            fresh = await SurrealDBConnectionManager.get_client()
            assert fresh is not client
            assert await _client.query(fresh, "RETURN [$auth.id, session::ns()];") == [None, "ns"]

    async def test_invalidate_with_the_server_unreachable_raises_an_authentication_error(self) -> None:
        """AC-29: a transport failure of the new client's open is an authentication error of invalidate() too."""
        async with _exchange_server("ws") as (proxy, client, _refreshable):
            await _signup_stored()
            proxy.refuse()

            with pytest.raises(SurrealDbAuthenticationError) as caught:
                await SurrealDBConnectionManager.invalidate()

            assert isinstance(caught.value.__cause__, SurrealDbConnectionError)
            assert SurrealDBConnectionManager.get_session_token() is None
            await _refused_by_invalidate(client)

            proxy.accept()
            fresh = await SurrealDBConnectionManager.get_client()
            assert fresh is not client
            assert await _client.query(fresh, "RETURN [$auth.id, session::ns()];") == [None, "ns"]

    def test_the_documented_exception_class_is_kept(self) -> None:
        """The v0.50.0 sentence holds: an ``except SurrealDbAuthenticationError`` catches every failure."""
        doc = SurrealDBConnectionManager.invalidate.__doc__ or ""
        assert ":raises SurrealDbAuthenticationError: if the server refuses either step." in doc
        assert "``__cause__``" in doc


# ==================== Renewal of the configured identity (E1, expiry) ====================


_E1_USER = "res_e1_owner"
_E1_PASSWORD = "e1-passphrase"
_E1_TABLE = "res_e1_row"


class TestConfiguredRenewalExpiryE2E:
    """AC-6 (E1): the configured identity is renewed before its token expires, also after ``invalidate()``; with
    ``renew_access=False`` an HTTP request after the token's duration fails as in v0.50.0 and nothing runs."""

    async def test_the_configured_identity_keeps_working_after_its_token_duration(self) -> None:
        manager = SurrealDBConnectionManager
        async with orm_client(_EXCHANGE_TABLE, _E1_TABLE) as root:
            await _client.query(root, f"REMOVE USER IF EXISTS {_E1_USER} ON ROOT;")
            await _client.query(
                root,
                f"DEFINE USER {_E1_USER} ON ROOT PASSWORD '{_E1_PASSWORD}' ROLES OWNER DURATION FOR TOKEN 2s, FOR SESSION 1h;",
            )
            await _client.query(root, f"DEFINE TABLE {_EXCHANGE_TABLE} SCHEMALESS PERMISSIONS FULL;")
            await _define_exchange_access(root)
            try:
                async with CuttableProxy() as proxy:
                    for name, scheme, renew in (("e1_http", "http", True), ("e1_ws", "ws", True), ("e1_fixed", "http", False)):
                        manager.add_connection(
                            name,
                            url=proxy.url(scheme),
                            user=_E1_USER,
                            password=_E1_PASSWORD,
                            namespace="ns",
                            database="db",
                            renew_access=renew,
                            reconnect=_FAST,
                        )
                    for name in ("e1_http", "e1_ws"):
                        async with manager.using(name):
                            await _signup_stored()
                            await manager.invalidate()
                    async with manager.using("e1_fixed"):
                        fixed = await manager.get_client()
                        assert await _client.query(fixed, "RETURN $token.ID;") == _E1_USER

                    await asyncio.sleep(5.0)  # a 2 s token: expired for 3 s at least

                    async with manager.using("e1_http"):
                        await _client.create(await manager.get_client(), _sdk.RecordID(_E1_TABLE, "http"), {})
                    async with manager.using("e1_ws"):
                        before = await manager.get_client()
                        await _Watch(before).cut(proxy)
                        after = await manager.get_client()
                        assert await _client.query(after, "RETURN [$auth.id, $token.ID, session::ns()];") == [
                            None,
                            _E1_USER,
                            "ns",
                        ]
                    async with manager.using("e1_fixed"):
                        with pytest.raises(SurrealDbConnectionError) as caught:
                            await _client.create(fixed, _sdk.RecordID(_E1_TABLE, "fixed"), {})
                        assert caught.value.retryable is False

                rows = await _client.query(root, f"SELECT VALUE record::id(id) FROM {_E1_TABLE};")
                assert rows == ["http"], "the renewed request ran once; the refused one did not run"
            finally:
                with contextlib.suppress(Exception):
                    await _client.query(root, f"REMOVE USER IF EXISTS {_E1_USER} ON ROOT;")
                with contextlib.suppress(Exception):
                    await _client.query(root, f"REMOVE ACCESS IF EXISTS {_EXCHANGE_ACCESS} ON DATABASE;")


# ==================== Reconnect behind the identity guard (E2E) ====================


#: A fast reconnect: the SDK's number of attempts, short waits between them.
_FAST = ReconnectPolicy(delay=0.05, max_delay=0.2)
#: Who the connection's own session runs as.
_WHO = "RETURN [$auth.id, session::ac()];"
#: The requests that set a connection up, sent before any data request.
_SETUP = {"version", "use", "signin", "authenticate"}


class _Watch:
    """The status events of a guarded client, through the guard's internal observer hook."""

    def __init__(self, client: Any) -> None:
        self.reconnecting = asyncio.Event()
        self.reconnected = asyncio.Event()
        self.disconnected = asyncio.Event()
        client._orm_guard.observers.append(self._on)

    def _on(self, event: str) -> None:
        if event == "reconnecting":
            self.reconnecting.set()
        elif event == "connected" and self.reconnecting.is_set():
            self.reconnected.set()
        elif event == "disconnected":
            self.disconnected.set()

    async def cut(self, proxy: CuttableProxy, *, until: str = "reconnecting") -> int:
        """Cut *proxy* and wait for the event *until*; the number of connections the proxy carried before."""
        before = proxy.connections
        proxy.cut()
        await asyncio.wait_for(getattr(self, until).wait(), 10)
        return before


def _sql(params: Any) -> Any:
    return params[0] if isinstance(params, list) and params else None


def _is_check(method: str, params: Any) -> bool:
    return method == "query" and _sql(params) == _client._CONFIRM_IDENTITY


def _until_first_data_query(log: Any) -> list[tuple[str, Any]]:
    """The requests a connection carried before its first data query (the identity confirmation is not one)."""
    for index, (method, params) in enumerate(log.requests):
        if method == "query" and not _is_check(method, params):
            return list(log.requests[:index])
    return list(log.requests)


def _data_requests(log: Any) -> list[str]:
    """The methods of the requests a connection carried that neither set it up nor confirmed its identity."""
    return [method for method, params in log.requests if method not in _SETUP and not _is_check(method, params)]


async def _record_user(*, store: bool) -> Any:
    """A new record user of the exchange access method, signed up through the manager; its record id."""
    email = f"{uuid4().hex}@example.test"
    await SurrealDBConnectionManager.signup(
        access=_EXCHANGE_ACCESS, variables={"email": email, "pass": _EXCHANGE_PASSWORD}, store=store
    )
    record, _access = await _client.query(await SurrealDBConnectionManager.get_client(), _WHO)
    return record


async def _token_of_another_user() -> tuple[str, Any]:
    """A token of another record user of the same access method, signed up on a client of its own: the token and
    the user's record id."""
    from surreal_orm_lite.auth import build_auth_payload

    payload = build_auth_payload(
        access=_EXCHANGE_ACCESS,
        variables={"email": f"{uuid4().hex}@example.test", "pass": _EXCHANGE_PASSWORD},
        default_namespace="ns",
        default_database="db",
    )
    async with SurrealDBConnectionManager.ephemeral_client() as other:
        tokens = await other.signup(payload)
        record, _access = await _client.query(other, _WHO)
    return tokens.access, record


@pytest.mark.usefixtures("no_session")
class TestReconnectE2E:
    """AC-1, AC-4, AC-24: a dropped WebSocket reconnects through the SDK; the requests made meanwhile wait and run on
    the same client, once its identity is confirmed."""

    async def test_a_request_made_while_the_connection_is_down_runs_once_it_is_back(self) -> None:
        async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
            watch = _Watch(client)
            before = await watch.cut(proxy)

            answer = await asyncio.wait_for(
                _client.query(await SurrealDBConnectionManager.get_client(), "RETURN [41, session::ns(), session::db()];"),
                10,
            )

            assert answer == [41, "ns", "db"]
            assert await SurrealDBConnectionManager.get_client() is client
            assert proxy.connections == before + 1
            setup = _until_first_data_query(proxy.log[before])
            assert [request for request in setup if _is_check(*request)] != []
            assert sum(1 for request in proxy.log[before].requests if _is_check(*request)) == 1

    async def test_a_reconnect_given_up_fails_the_waiting_request_and_the_next_call_gets_a_new_client(self) -> None:
        async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
            record = await _record_user(store=True)
            watch = _Watch(client)
            proxy.refuse()
            await watch.cut(proxy)

            with pytest.raises(SurrealDbConnectionError) as caught:
                await asyncio.wait_for(_client.query(client, _WHO), 15)

            assert caught.value.retryable is True and caught.value.may_have_run is False
            proxy.accept()
            fresh = await SurrealDBConnectionManager.get_client()
            assert fresh is not client
            assert await _client.query(fresh, "RETURN [$auth.id, session::ac(), session::ns(), session::db()];") == [
                record,
                _EXCHANGE_ACCESS,
                "ns",
                "db",
            ]

    async def test_a_client_built_under_older_settings_is_replaced_at_its_reconnect(self) -> None:
        async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
            watch = _Watch(client)
            await SurrealDBConnectionManager.set_namespace("res_other_ns")
            await watch.cut(proxy)

            with pytest.raises(SurrealDbConnectionError) as caught:
                await asyncio.wait_for(_client.query(client, "RETURN 1;"), 10)

            assert str(caught.value) == connection_manager._DROPPED_TEXT
            assert caught.value.retryable is True and caught.value.may_have_run is False
            fresh = await SurrealDBConnectionManager.get_client()
            assert fresh is not client
            assert await _client.query(fresh, "RETURN session::ns();") == "res_other_ns"


#: The table of the in-flight tests: each ``CREATE`` on it takes half a second (a ``sleep`` in an event).
_IN_FLIGHT_TABLE = "ResInFlight"
#: A request that is still running when the test cuts the connection.
_SLOW = "RETURN sleep(500ms);"
#: How many slow queries and how many creates are in flight at the cut.
_IN_FLIGHT_EACH = 10


class ResInFlight(BaseSurrealModel):
    id: str
    n: int = 0


@contextlib.asynccontextmanager
async def _in_flight_server(reconnect: ReconnectPolicy) -> AsyncIterator[tuple[CuttableProxy, Any]]:
    """The default connection, as root, through a proxy, with :data:`_IN_FLIGHT_TABLE` defined: the proxy and this
    loop's shared client. The table is removed afterwards, through a direct connection."""
    async with CuttableProxy() as proxy:
        SurrealDBConnectionManager.set_connection(
            url=proxy.url(), user="root", password="root", namespace="ns", database="db", reconnect=reconnect
        )
        client = await SurrealDBConnectionManager.get_client()
        try:
            await _client.query(
                client,
                f"REMOVE TABLE IF EXISTS {_IN_FLIGHT_TABLE}; DEFINE TABLE {_IN_FLIGHT_TABLE} SCHEMALESS;"
                f" DEFINE EVENT slow ON TABLE {_IN_FLIGHT_TABLE} WHEN $event = 'CREATE' THEN {{ sleep(500ms) }};",
            )
            yield proxy, client
        finally:
            await SurrealDBConnectionManager.unset_connection()
            proxy.accept()
            async with orm_client(_IN_FLIGHT_TABLE):
                pass
            await SurrealDBConnectionManager.unset_connection()


async def _sent(log: Any, start: int, count: int) -> None:
    """Wait until the connection of *log* carried *count* requests after its first *start* ones."""
    async with asyncio.timeout(10):
        while len(log.requests) - start < count:
            await asyncio.sleep(0.005)


@pytest.mark.usefixtures("no_session")
class TestInFlightE2E:
    """AC-2: the requests in flight when a WebSocket drops either succeed or raise a retryable connection error that
    says they may have run; none is sent again. A request that never reached the transport says it did not run."""

    async def test_requests_caught_by_a_drop_may_have_run_and_none_is_sent_twice(self) -> None:
        async with _in_flight_server(_FAST) as (proxy, client):
            watch = _Watch(client)
            log = proxy.log[-1]
            start = len(log.requests)
            ids = [f"row{index}" for index in range(_IN_FLIGHT_EACH)]
            calls = [asyncio.ensure_future(_client.query(client, _SLOW)) for _ in range(_IN_FLIGHT_EACH)]
            calls += [asyncio.ensure_future(ResInFlight(id=row, n=index).save()) for index, row in enumerate(ids)]
            await _sent(log, start, len(calls))

            await watch.cut(proxy)
            outcomes = await asyncio.wait_for(asyncio.gather(*calls, return_exceptions=True), 15)

            failed = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
            assert all(isinstance(outcome, SurrealDbConnectionError) for outcome in failed), failed
            assert all(outcome.retryable is True and outcome.may_have_run is True for outcome in failed), failed
            # The slow queries cannot have answered before the cut.
            assert all(isinstance(outcome, SurrealDbConnectionError) for outcome in outcomes[:_IN_FLIGHT_EACH])
            await asyncio.wait_for(watch.reconnected.wait(), 10)
            sent = [request_id for connection in proxy.log for request_id in connection.ids]
            assert None not in sent
            assert len(sent) == len(set(sent)), "a request was sent twice"
            assert await SurrealDBConnectionManager.get_client() is client
            # The creates the server started before the cut are over once a longer sleep, started after it, is.
            await _client.query(client, "RETURN sleep(600ms);")
            rows = await _client.query(client, f"SELECT VALUE record::id(id) FROM {_IN_FLIGHT_TABLE};")
            assert len(rows) == len(set(rows)) and set(rows) <= set(ids)
            saved = {
                row
                for row, outcome in zip(ids, outcomes[_IN_FLIGHT_EACH:], strict=True)
                if not isinstance(outcome, BaseException)
            }
            assert saved <= set(rows)

    async def test_a_request_refused_by_a_client_that_gave_up_did_not_run(self) -> None:
        async with _in_flight_server(_FAST) as (proxy, client):
            watch = _Watch(client)
            proxy.refuse()
            before = await watch.cut(proxy, until="disconnected")

            with pytest.raises(SurrealDbConnectionError) as caught:
                await asyncio.wait_for(_client.query(client, _SLOW), 10)

            assert caught.value.retryable is True and caught.value.may_have_run is False
            assert proxy.connections == before
            assert all(_SLOW not in [_sql(params) for _method, params in connection.requests] for connection in proxy.log)

    async def test_a_request_that_timed_out_waiting_for_the_reconnect_did_not_run(self) -> None:
        async with _in_flight_server(ReconnectPolicy(attempts=None, delay=0.2, max_delay=0.2)) as (proxy, client):
            watch = _Watch(client)
            proxy.refuse()
            before = await watch.cut(proxy)

            with client.timeout(0.3), pytest.raises(SurrealDbConnectionError) as caught:
                await asyncio.wait_for(_client.query(client, _SLOW), 10)

            assert caught.value.retryable is False and caught.value.may_have_run is False
            assert proxy.connections == before
            proxy.accept()
            await asyncio.wait_for(watch.reconnected.wait(), 10)
            assert await asyncio.wait_for(_client.query(client, "RETURN 7;"), 10) == 7
            assert all(_SLOW not in [_sql(params) for _method, params in connection.requests] for connection in proxy.log)


@pytest.mark.usefixtures("no_session")
class TestIdentityGuardE2E:
    """AC-3 (c), (d): after a reconnect, a request runs under the identity the manager put on the client, or not at
    all."""

    @pytest.mark.parametrize("store", [True, False], ids=["store", "no-store"])
    async def test_an_identity_survives_a_reconnect_on_the_same_client(self, store: bool) -> None:
        async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
            record = await _record_user(store=store)
            watch = _Watch(client)
            await watch.cut(proxy)

            assert await asyncio.wait_for(_client.query(client, _WHO), 10) == [record, _EXCHANGE_ACCESS]
            assert await SurrealDBConnectionManager.get_client() is client

    @pytest.mark.parametrize("forget", ["clear_session", "invalidate_on_another_loop"])
    async def test_a_session_forgotten_while_the_connection_was_down_is_never_resumed(self, forget: str) -> None:
        async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
            await _record_user(store=True)
            if forget == "clear_session":
                SurrealDBConnectionManager.clear_session()
            else:
                await asyncio.to_thread(asyncio.run, SurrealDBConnectionManager.invalidate())
            watch = _Watch(client)
            before = await watch.cut(proxy)

            with pytest.raises(SurrealDbConnectionError) as caught:
                await asyncio.wait_for(_client.query(client, _WHO), 10)

            assert str(caught.value) == connection_manager._DROPPED_TEXT
            assert caught.value.retryable is True and caught.value.may_have_run is False
            assert set(proxy.log[before].methods()) <= {"version", "use", "authenticate"}
            fresh = await SurrealDBConnectionManager.get_client()
            assert fresh is not client
            assert await _client.query(fresh, "RETURN [$auth.id, $token.ID];") == [None, "root"]


@pytest.mark.usefixtures("no_session")
class TestRawIdentityCallsE2E:
    """AC-30: an identity set with raw SDK calls on a ``get_client()`` client does not survive a reconnect; the
    identity the manager put on the client comes back, or nothing runs."""

    async def test_raw_authenticate_on_a_stored_session_does_not_survive_a_reconnect(self) -> None:
        async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
            stored_record = await _record_user(store=True)
            stored = SurrealDBConnectionManager.get_session_token()
            other, other_record = await _token_of_another_user()
            await client.authenticate(other)
            assert (await _client.query(client, _WHO))[0] == other_record
            watch = _Watch(client)
            before = await watch.cut(proxy, until="reconnected")

            assert await asyncio.wait_for(_client.query(client, _WHO), 10) == [stored_record, _EXCHANGE_ACCESS]

            setup = _until_first_data_query(proxy.log[before])
            checks = [index for index, request in enumerate(setup) if _is_check(*request)]
            assert len(checks) == 1
            assert ("authenticate", [stored]) in setup[checks[0] :], "the stored session is put back before any request"
            assert await SurrealDBConnectionManager.get_client() is client
            assert SurrealDBConnectionManager.get_session_token() == stored

    async def test_raw_authenticate_on_an_unstored_identity_loses_it_at_a_reconnect(self) -> None:
        async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
            await _record_user(store=False)
            other, _other_record = await _token_of_another_user()
            await client.authenticate(other)
            watch = _Watch(client)
            before = await watch.cut(proxy, until="reconnected")

            with pytest.raises(SurrealDbAuthenticationError) as caught:
                await asyncio.wait_for(_client.query(client, _WHO), 10)

            assert str(caught.value) == _lost_identity_text()
            with pytest.raises(SurrealDbAuthenticationError) as later:
                await SurrealDBConnectionManager.get_client()
            assert str(later.value) == _lost_identity_text()
            assert all(_data_requests(log) == [] for log in proxy.log[before:])
            await SurrealDBConnectionManager.invalidate()
            fresh = await SurrealDBConnectionManager.get_client()
            assert await _client.query(fresh, "RETURN [$auth.id, $token.ID];") == [None, "root"]

    async def test_raw_authenticate_on_the_configured_identity_replaces_the_client_at_a_reconnect(self) -> None:
        async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
            other, _other_record = await _token_of_another_user()
            await client.authenticate(other)
            watch = _Watch(client)
            await watch.cut(proxy, until="reconnected")

            with pytest.raises(SurrealDbConnectionError) as caught:
                await asyncio.wait_for(_client.query(client, _WHO), 10)

            assert str(caught.value) == connection_manager._DROPPED_TEXT
            assert caught.value.retryable is True and caught.value.may_have_run is False
            fresh = await SurrealDBConnectionManager.get_client()
            assert fresh is not client
            claims = await _client.query(fresh, "RETURN $token;")
            assert claims["ID"] == "root"
            assert not {"NS", "DB", "AC"} & set(claims)

    async def test_the_token_setter_on_a_stored_session_does_not_survive_a_reconnect(self) -> None:
        async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
            stored_record = await _record_user(store=True)
            stored = SurrealDBConnectionManager.get_session_token()
            other, _other_record = await _token_of_another_user()
            client.token = other
            watch = _Watch(client)
            before = await watch.cut(proxy, until="reconnected")

            assert await asyncio.wait_for(_client.query(client, _WHO), 10) == [stored_record, _EXCHANGE_ACCESS]

            setup = _until_first_data_query(proxy.log[before])
            assert sum(1 for request in setup if _is_check(*request)) == 1
            assert await SurrealDBConnectionManager.get_client() is client
            replayed = [params for method, params in setup if method == "authenticate"]
            if replayed and replayed[0] == [other]:
                check = next(index for index, request in enumerate(setup) if _is_check(*request))
                assert ("authenticate", [stored]) in setup[check:], "the stored session is put back before any request"
            else:
                # The setter did not change the identity replayed on this line: the client kept the stored session.
                assert replayed[:1] == [[stored]]


#: A table no record user may read (``PERMISSIONS NONE``), with one row.
_GUARDED_TABLE = "res_guard_secret"


async def _define_guarded_table(client: Any) -> None:
    """Define :data:`_GUARDED_TABLE` with *client* (root); :func:`_guarded_table_removed` removes it."""
    await _client.query(client, f"REMOVE TABLE IF EXISTS {_GUARDED_TABLE};")
    await _client.query(client, f"DEFINE TABLE {_GUARDED_TABLE} SCHEMALESS PERMISSIONS NONE;")
    await _client.query(client, f"UPSERT {_GUARDED_TABLE}:one SET value = 1;")


@contextlib.asynccontextmanager
async def _guarded_table_removed() -> AsyncIterator[None]:
    """:data:`_GUARDED_TABLE` removed after the block, on a root client of its own; the default connection unset."""
    try:
        yield
    finally:
        async with orm_client(_GUARDED_TABLE):
            pass
        await SurrealDBConnectionManager.unset_connection()


@pytest.mark.usefixtures("no_session")
class TestIdentityBetweenReconnectsE2E:
    """I1 outside a reconnect: a request on a shared client runs under the identity the manager put on the client, or
    is refused before anything is sent, with a retryable error."""

    @pytest.mark.parametrize("store", [True, False], ids=["store", "no-store"])
    async def test_an_http_client_that_carries_a_session_never_sends_the_configured_token(self, store: bool) -> None:
        """Whatever puts the configured identity's token back on the client, an ORM request does not run under it."""
        async with _guarded_table_removed(), _exchange_server("http") as (_proxy, client, _refreshable):
            await _define_guarded_table(client)
            configured = client.token
            record = await _record_user(store=store)
            client.token = configured

            if not store:
                # Nothing keeps a store=False token: the identity is lost, and nothing runs under another one.
                with pytest.raises(SurrealDbAuthenticationError) as caught:
                    await _client.query(client, f"SELECT * FROM {_GUARDED_TABLE};")
                assert str(caught.value) == _lost_identity_text()
                return
            assert await _client.query(client, _WHO) == [record, _EXCHANGE_ACCESS]
            assert await _client.query(client, f"SELECT * FROM {_GUARDED_TABLE};") == []

    async def test_a_raw_authenticate_on_an_http_client_is_not_undone(self) -> None:
        async with _exchange_server("http") as (_proxy, client, _refreshable):
            await _record_user(store=True)
            other, other_record = await _token_of_another_user()
            await client.authenticate(other)

            assert await _client.query(client, _WHO) == [other_record, _EXCHANGE_ACCESS]


#: A record access method whose tokens last one second, without refresh tokens.
_SHORT_ACCESS = "res_guard_short_acct"


@pytest.mark.usefixtures("no_session")
class TestIdentityGuardExpiryE2E:
    """AC-3 (a), (b) — E2, E3: a session whose token expired while the connection was up is refused when the
    connection comes back; no request runs before that is known, and none runs under another identity."""

    @staticmethod
    async def _short_session(client: Any, *, store: bool) -> None:
        await _client.query(client, f"REMOVE ACCESS IF EXISTS {_SHORT_ACCESS} ON DATABASE;")
        await _client.query(
            client,
            f"DEFINE ACCESS {_SHORT_ACCESS} ON DATABASE TYPE RECORD {_EXCHANGE_SIGNUP} DURATION FOR TOKEN 1s, FOR SESSION 1h;",
        )
        await SurrealDBConnectionManager.signup(
            access=_SHORT_ACCESS, variables={"email": f"{uuid4().hex}@example.test", "pass": _EXCHANGE_PASSWORD}, store=store
        )

    @staticmethod
    async def _drop_access() -> None:
        async with orm_client(_EXCHANGE_TABLE) as root:
            with contextlib.suppress(Exception):
                await _client.query(root, f"REMOVE ACCESS IF EXISTS {_SHORT_ACCESS} ON DATABASE;")

    async def test_an_expired_stored_session_is_refused_and_forgotten_at_the_reconnect(self) -> None:
        try:
            async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
                await self._short_session(client, store=True)
                await asyncio.sleep(4.0)  # a 1 s token: expired for 3 s at least
                watch = _Watch(client)
                before = await watch.cut(proxy)

                outcomes = await asyncio.wait_for(
                    asyncio.gather(*(_client.query(client, _WHO) for _ in range(3)), return_exceptions=True), 10
                )

                assert all(isinstance(outcome, SurrealDbAuthenticationError) for outcome in outcomes), outcomes
                assert SurrealDBConnectionManager.get_session_token() is None
                assert set(proxy.log[before].methods()) <= {"version", "use", "authenticate"}
                fresh = await SurrealDBConnectionManager.get_client()
                assert fresh is not client
                assert await _client.query(fresh, "RETURN [$auth.id, $token.ID];") == [None, "root"]
        finally:
            await self._drop_access()

    async def test_an_expired_unstored_identity_is_lost_at_the_reconnect(self) -> None:
        try:
            async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
                await self._short_session(client, store=False)
                await asyncio.sleep(4.0)  # a 1 s token: expired for 3 s at least
                watch = _Watch(client)
                before = await watch.cut(proxy)

                with pytest.raises(SurrealDbAuthenticationError) as caught:
                    await asyncio.wait_for(_client.query(client, _WHO), 10)

                assert str(caught.value) == _lost_identity_text()
                assert all(_data_requests(log) == [] for log in proxy.log[before:])
                with pytest.raises(SurrealDbAuthenticationError) as later:
                    await SurrealDBConnectionManager.get_client()
                assert str(later.value) == _lost_identity_text()
                await SurrealDBConnectionManager.invalidate()
                fresh = await SurrealDBConnectionManager.get_client()
                assert await _client.query(fresh, "RETURN [$auth.id, $token.ID];") == [None, "root"]
        finally:
            await self._drop_access()


#: The table the live-stream tests watch, open to record users.
_LIVE_TABLE = "ResLiveRow"


class ResLiveRow(BaseSurrealModel):
    id: str
    n: int = 0


@pytest.fixture
def fast_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    """The streams' own resubscription backoff shrunk, so the tests measure behaviour, not patience."""
    from surreal_orm_lite.live import LiveModelStream, LiveStream

    for cls in (LiveStream, LiveModelStream):
        monkeypatch.setattr(cls, "reconnect_delay", 0.05)
        monkeypatch.setattr(cls, "reconnect_max_delay", 0.2)


async def _define_live_table(client: Any) -> None:
    await _client.query(
        client, f"REMOVE TABLE IF EXISTS {_LIVE_TABLE}; DEFINE TABLE {_LIVE_TABLE} SCHEMALESS PERMISSIONS FULL;"
    )


async def _drop_live_table() -> None:
    async with orm_client(_LIVE_TABLE):
        pass
    await SurrealDBConnectionManager.unset_connection()


async def _moved(stream: Any, old: Any, timeout: float = 10.0) -> None:
    """Until *stream* runs under a live query other than *old*."""
    async with asyncio.timeout(timeout):
        while stream.live_id is None or stream.live_id == old:
            await asyncio.sleep(0.01)


async def _next(stream: Any, timeout: float = 5.0) -> Any:
    async with asyncio.timeout(timeout):
        return await anext(stream)


async def _server_lives() -> list[str]:
    """The live queries the server holds on :data:`_LIVE_TABLE`, read on a connection of its own."""
    async with SurrealDBConnectionManager.ephemeral_client() as root:
        await root.signin({"username": "root", "password": "root"})
        await root.use("ns", "db")
        info = await _client.query(root, f"INFO FOR TABLE {_LIVE_TABLE};")
    return sorted(dict(info.get("lives") or {}))


def _live_selects(proxy: CuttableProxy) -> int:
    """How many ``LIVE SELECT`` statements the connections of *proxy* carried."""
    return sum(
        1
        for connection in proxy.log
        for method, params in connection.requests
        if method == "query" and "LIVE SELECT" in str(_sql(params)).upper()
    )


async def _ends_at_once(query_uuid: Any) -> bool:
    """Whether a reader of *query_uuid* ends at once (the uuid is marked killed)."""
    reader = SurrealDBConnectionManager.subscribe_live(query_uuid)
    try:
        await asyncio.wait_for(anext(reader), 1)
    except StopAsyncIteration:
        return True
    except TimeoutError:
        return False
    finally:
        await reader.aclose()
    return False


@pytest.mark.usefixtures("no_session", "fast_streams")
class TestKillDuringReconnectE2E:
    """AC-20, D20: a KILL made while the SDK reconnects the shared client waits for it, and one caught by the drop
    never retires the client: the guard owns its lifecycle."""

    async def test_a_stop_and_a_watch_exit_during_the_outage_keep_the_shared_client(self) -> None:
        try:
            async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
                await _define_live_table(client)
                watch = _Watch(client)
                first = await ResLiveRow.objects().watch().start()
                second = await ResLiveRow.objects().watch().start()
                entered, leave = asyncio.Event(), asyncio.Event()
                block_ids: list[Any] = []

                async def _block() -> None:
                    async with ResLiveRow.objects().watch() as stream:
                        block_ids.append(stream.live_id)
                        entered.set()
                        await leave.wait()

                blocker = asyncio.ensure_future(_block())
                await asyncio.wait_for(entered.wait(), 5)
                first_id, second_id = first.live_id, second.live_id
                proxy.refuse()
                await watch.cut(proxy)

                stopping = asyncio.ensure_future(first.stop())
                leave.set()
                await asyncio.sleep(0.1)  # both KILLs wait for the reconnect
                proxy.accept()
                await asyncio.wait_for(asyncio.gather(stopping, blocker), 10)
                await asyncio.wait_for(watch.reconnected.wait(), 10)

                assert await SurrealDBConnectionManager.get_client() is client
                assert not _client.is_retired(client)
                await _moved(second, second_id)
                await ResLiveRow(id="still", n=1).save()
                event = await _next(second)
                assert str(event["record"].id) == "still"
                assert await _ends_at_once(first_id) and await _ends_at_once(block_ids[0])
                assert await _server_lives() == [str(second.live_id)]
                await second.stop()
        finally:
            await _drop_live_table()

    async def test_a_kill_caught_by_the_drop_keeps_the_shared_client(self) -> None:
        try:
            async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
                await _define_live_table(client)
                watch = _Watch(client)
                first = await ResLiveRow.objects().watch().start()
                second = await ResLiveRow.objects().watch().start()
                first_id, second_id = first.live_id, second.live_id

                async def _caught(_query_uuid: Any) -> None:
                    # In flight when the socket goes: the SDK fails the request once its reader stopped.
                    proxy.cut()
                    await asyncio.wait_for(watch.reconnecting.wait(), 5)
                    raise _sdk.ConnectionUnavailableError("the connection dropped during the request")

                client.kill = _caught
                try:
                    await asyncio.wait_for(first.stop(), 10)
                finally:
                    del client.kill
                await asyncio.wait_for(watch.reconnected.wait(), 10)

                assert first.is_active is False
                assert await SurrealDBConnectionManager.get_client() is client
                assert not _client.is_retired(client)
                await _moved(second, second_id)
                await ResLiveRow(id="kept", n=2).save()
                assert str((await _next(second))["record"].id) == "kept"
                assert await _ends_at_once(first_id)
                await second.stop()
        finally:
            await _drop_live_table()


@pytest.mark.usefixtures("no_session", "fast_streams")
class TestUnstoredStreamAcrossReconnectE2E:
    """AC-21, D19: a stream opened under ``signin(store=False)`` resubscribes on the same client after a reconnect
    only while that client still carries the very stamp the stream started under."""

    async def test_it_resubscribes_on_the_same_client_after_a_cut(self) -> None:
        try:
            async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
                await _define_live_table(client)
                record = await _record_user(store=False)
                watch = _Watch(client)
                async with ResLiveRow.objects().live() as stream:
                    old = stream.live_id
                    await watch.cut(proxy)
                    await _moved(stream, old)

                    await ResLiveRow(id="mine", n=3).save()

                    assert (await _next(stream)).record_id.split(":", 1)[-1] == "mine"
                    assert await SurrealDBConnectionManager.get_client() is client
                    assert await _client.query(client, _WHO) == [record, _EXCHANGE_ACCESS]
        finally:
            await _drop_live_table()

    async def test_it_ends_after_the_sdk_gave_up(self) -> None:
        try:
            async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
                await _define_live_table(client)
                await _record_user(store=False)
                watch = _Watch(client)
                async with ResLiveRow.objects().live() as stream:
                    stream.reconnect_max_attempts = None
                    subscribed = _live_selects(proxy)
                    proxy.refuse()
                    await watch.cut(proxy, until="disconnected")
                    proxy.accept()

                    with pytest.raises(SurrealDbAuthenticationError):
                        await _next(stream, timeout=10)
                    assert stream.is_active is False
                    assert _live_selects(proxy) == subscribed, "resubscribed on a new client"
        finally:
            await _drop_live_table()

    async def test_it_ends_after_another_unstored_signin_on_the_same_client(self) -> None:
        try:
            async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
                await _define_live_table(client)
                await _record_user(store=False)
                watch = _Watch(client)
                async with ResLiveRow.objects().live() as stream:
                    other = await _record_user(store=False)
                    assert await SurrealDBConnectionManager.get_client() is client
                    before = proxy.connections
                    await watch.cut(proxy)

                    with pytest.raises(SurrealDbAuthenticationError):
                        await _next(stream, timeout=10)
                    assert stream.is_active is False
                    await asyncio.wait_for(watch.reconnected.wait(), 10)
                    assert await _client.query(client, _WHO) == [other, _EXCHANGE_ACCESS]
                    assert proxy.connections == before + 1
                    assert await _server_lives() == []
        finally:
            await _drop_live_table()


# ==================== Public on() and get_status() (Task 11: AC-15, AC-25) ====================


#: The connection events of on(); the SDK's "using" is not one of them.
_EVENTS = ("connecting", "connected", "reconnecting", "disconnected", "error", "auth")
#: The status events of a WebSocket client, as on() forwards them.
_STATUS_EVENTS = ("connecting", "connected", "reconnecting", "disconnected")


class _Events:
    """Every event the default connection's on() listeners receive: ``(event, arguments, thread id)``, in order."""

    def __init__(self, *events: str) -> None:
        self.seen: list[tuple[str, tuple[Any, ...], int]] = []
        self.changed = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self.unsubscribers = [
            SurrealDBConnectionManager.on(event, functools.partial(self._on, event))  # type: ignore[arg-type]
            for event in events or _EVENTS
        ]

    def _on(self, event: str, *args: Any) -> None:
        self.seen.append((event, args, threading.get_ident()))
        if threading.get_ident() == threading.main_thread().ident:
            self.changed.set()

    def names(self, start: int = 0) -> list[str]:
        return [event for event, _, _ in self.seen[start:]]

    def close(self) -> None:
        for unsubscribe in self.unsubscribers:
            unsubscribe()

    async def until(self, event: str, start: int = 0, timeout: float = 15.0) -> None:
        """Wait until *event* was received after the first *start* events."""

        async def wait() -> None:
            while event not in self.names(start):
                self.changed.clear()
                await self.changed.wait()

        await asyncio.wait_for(wait(), timeout)


def _collapsed(names: list[str]) -> list[str]:
    """*names* with each run of the same event as one (the SDK may send ``connected`` more than once per socket)."""
    return [name for index, name in enumerate(names) if index == 0 or names[index - 1] != name]


@pytest.mark.usefixtures("scripted")
class TestEvents:
    """AC-15 (unit): on() validates before registering, registers on the routed connection and returns an idempotent
    unsubscribe; the guard forwards a shared client's status events and errors, never a refused client's;
    get_status() never opens a client."""

    @pytest.mark.parametrize("event", ["using", "bogus", "", 1, None])
    def test_an_unknown_event_raises_value_error_and_registers_nothing(self, event: Any) -> None:
        listeners = vars(default_connection_class())[_P + "listeners"]

        with pytest.raises(ValueError, match="event"):
            SurrealDBConnectionManager.on(event, print)

        assert all(not callbacks for callbacks in listeners.values())

    @pytest.mark.parametrize("callback", [None, 1, "print"])
    def test_a_callback_that_is_not_callable_raises_type_error_and_registers_nothing(self, callback: Any) -> None:
        listeners = vars(default_connection_class())[_P + "listeners"]

        with pytest.raises(TypeError, match="callable"):
            SurrealDBConnectionManager.on("connected", callback)

        assert all(not callbacks for callbacks in listeners.values())

    def test_an_unknown_event_is_reported_before_a_non_callable(self) -> None:
        with pytest.raises(ValueError):
            SurrealDBConnectionManager.on("bogus", None)  # type: ignore[arg-type]

    def test_every_event_is_accepted(self) -> None:
        seen: list[Any] = []
        for event in _EVENTS:
            SurrealDBConnectionManager.on(event, seen.append)  # type: ignore[arg-type]
        listeners = vars(default_connection_class())[_P + "listeners"]
        assert {event: len(listeners[event]) for event in _EVENTS} == dict.fromkeys(_EVENTS, 1)

    def test_unsubscribe_stops_delivery_and_is_idempotent(self) -> None:
        seen: list[Any] = []
        unsubscribe = SurrealDBConnectionManager.on("auth", seen.append)
        twice = SurrealDBConnectionManager.on("auth", seen.append)

        SurrealDBConnectionManager._set_stored(AuthTokens("a1", None))
        unsubscribe()
        unsubscribe()  # a second call removes nothing more: the other registration of the same callback stays
        SurrealDBConnectionManager._set_stored(AuthTokens("a2", None))
        twice()
        SurrealDBConnectionManager._set_stored(None)

        assert seen == [AuthTokens("a1", None), AuthTokens("a1", None), AuthTokens("a2", None)]

    async def test_the_listeners_belong_to_the_routed_connection(self) -> None:
        SurrealDBConnectionManager.add_connection("ev_b", url=_UNREACHABLE, user="u", password="p", namespace="n", database="d")
        try:
            on_b: list[Any] = []
            on_default: list[Any] = []
            async with SurrealDBConnectionManager.using("ev_b"):
                unsubscribe = SurrealDBConnectionManager.on("auth", on_b.append)
            SurrealDBConnectionManager.on("auth", on_default.append)
            b = SurrealDBConnectionManager._manager_for("ev_b")

            assert vars(b)[_P + "listeners"]["auth"] == [on_b.append]
            assert vars(default_connection_class())[_P + "listeners"]["auth"] == [on_default.append]
            b._set_stored(AuthTokens("b", None))
            assert (on_b, on_default) == ([AuthTokens("b", None)], [])
            unsubscribe()
            assert vars(b)[_P + "listeners"]["auth"] == []
        finally:
            await SurrealDBConnectionManager.remove_connection("ev_b")

    def test_get_status_without_a_client_is_disconnected(self) -> None:
        assert SurrealDBConnectionManager.get_status() == "disconnected"

    async def test_get_status_never_opens_a_client(self) -> None:
        assert SurrealDBConnectionManager.get_status() == "disconnected"
        assert SurrealDBConnectionManager._cached_client() is None

    async def test_get_status_reads_this_loops_ws_client(self) -> None:
        client, state = _shared("configured")

        assert SurrealDBConnectionManager.get_status() == "connected"
        client._set_status("reconnecting")
        assert SurrealDBConnectionManager.get_status() == "reconnecting"
        client._set_status("disconnected")  # refused: the ORM replaces it on the next call
        assert SurrealDBConnectionManager.get_status() == "disconnected"

    async def test_get_status_of_a_cached_client_that_is_not_ws_is_connected(self) -> None:
        loop = asyncio.get_running_loop()
        clients = vars(default_connection_class())[_P + "clients"]
        clients[loop] = _FakeServerClient()
        try:
            assert SurrealDBConnectionManager.get_status() == "connected"
        finally:
            clients.pop(loop, None)

    async def test_the_guard_forwards_status_events_with_their_arguments(self) -> None:
        events = _Events()
        client, _ = _shared("configured")
        start = len(events.seen)

        client._set_status("connecting")
        client._set_status("connected", "3.3.5")
        client._set_status("reconnecting")
        client._set_status("connected", "3.3.6")

        assert [(event, args) for event, args, _ in events.seen[start:]] == [
            ("connecting", ()),
            ("connected", ("3.3.5",)),
            ("reconnecting", ()),
            ("connected", ("3.3.6",)),
        ]

    async def test_an_error_is_normalised_with_the_sdk_error_as_cause(self) -> None:
        events = _Events("error")
        client, _ = _shared("configured")
        sdk_error = _sdk.ConnectionUnavailableError("the reconnect attempt failed")
        other = OSError("connection refused")
        server = RuntimeError("renewal refused")

        for error in (sdk_error, other, server):
            client._emit("error", error)

        forwarded = [args[0] for _, args, _ in events.seen]
        assert [type(error) for error in forwarded] == [
            SurrealDbConnectionError,
            SurrealDbConnectionError,
            surreal_orm_lite.SurrealDbError,
        ]
        assert [error.__cause__ for error in forwarded] == [sdk_error, other, server]
        assert all(isinstance(error, surreal_orm_lite.SurrealORMError) for error in forwarded)

    async def test_the_disconnect_that_refuses_the_client_is_forwarded_then_nothing_more(self) -> None:
        events = _Events()
        client, _ = _shared("configured")
        start = len(events.seen)

        client._set_status("reconnecting")
        client._emit("error", _sdk.ConnectionUnavailableError("attempt 1"))
        client._set_status("disconnected")  # the SDK gave up: the guard refuses the client in this event
        client._emit("error", _sdk.ConnectionUnavailableError("gave up"))  # the give-up's own error comes after
        client._emit("error", RuntimeError("the renewal timer failed"))
        client._set_status("connecting")

        assert events.names(start) == ["reconnecting", "error", "disconnected"]

    async def test_nothing_is_forwarded_from_a_client_the_orm_retired(self) -> None:
        events = _Events()
        client, _ = _shared("configured")
        start = len(events.seen)
        _client.refuse(client, "closed by the test")

        client._set_status("reconnecting")
        client._set_status("disconnected")
        client._emit("error", RuntimeError("late"))

        assert events.names(start) == []

    async def test_the_sdk_auth_and_using_events_are_not_relayed(self) -> None:
        events = _Events()
        client, _ = _shared("configured")
        start = len(events.seen)

        client._emit("auth", None, None)
        client._emit("using", "ns", "db", None)

        assert events.names(start) == []

    async def test_a_client_without_an_owner_forwards_nothing(self) -> None:
        events = _Events()
        client, _ = _guarded()
        client._set_status("reconnecting")
        client._emit("error", RuntimeError("x"))
        assert events.names() == []

    async def test_a_raising_or_async_listener_breaks_nothing(self, caplog: pytest.LogCaptureFixture) -> None:
        ran = asyncio.Event()
        seen: list[str] = []

        def raising() -> None:
            raise RuntimeError("listener bug")

        async def coroutine() -> None:
            ran.set()

        SurrealDBConnectionManager.on("reconnecting", raising)
        SurrealDBConnectionManager.on("reconnecting", coroutine)
        SurrealDBConnectionManager.on("reconnecting", lambda: seen.append("after"))
        client, state = _shared("configured")

        with caplog.at_level("ERROR", logger="surreal_orm_lite.connection_manager"):
            client._set_status("reconnecting")
            await asyncio.wait_for(ran.wait(), 5)

        assert "listener bug" in caplog.text
        assert seen == ["after"]
        assert state.generation == 1 and not _client.is_retired(client)


@pytest.mark.usefixtures("unset_default", "no_session")
@pytest.mark.skipif(not _embedded_engine_available(), reason="the installed surrealdb SDK has no embedded engine")
class TestEventsEmbedded:
    """AC-15 (embedded): get_status() reports the in-process engine; on() registers and never fires."""

    async def test_get_status_reports_the_engine_and_no_status_event_fires(self) -> None:
        assert SurrealDBConnectionManager.get_status() == "disconnected", "no connection set"
        async with embedded_database():
            events = _Events()
            assert SurrealDBConnectionManager.get_status() == "connected", "the block opened the engine"
            client = await SurrealDBConnectionManager.get_client()
            assert await _client.query(client, "RETURN 1;") == 1

            assert SurrealDBConnectionManager.get_status() == "connected"
            assert [name for name in events.names() if name != "auth"] == []
            await SurrealDBConnectionManager.close_connection()
            assert SurrealDBConnectionManager.get_status() == "disconnected"
            events.close()


@pytest.mark.usefixtures("no_session")
class TestEventsE2E:
    """AC-15, AC-25 (3 lines): the shared WebSocket client's events reach the connection's listeners in the SDK's
    order; nothing comes from short-lived clients or from a client the ORM refused; get_status() follows."""

    async def test_a_cut_and_reconnect_sends_reconnecting_then_connected(self) -> None:
        async with CuttableProxy() as proxy:
            SurrealDBConnectionManager.set_connection(proxy.url("ws"), "root", "root", "ns", "db", reconnect=_FAST)
            events = _Events()
            try:
                client = await SurrealDBConnectionManager.get_client()
                assert _collapsed(events.names()) == ["connecting", "connected"]
                version = events.seen[1][1]
                assert len(version) == 1 and isinstance(version[0], str)
                assert re.match(r"\d+\.\d+\.\d+", version[0]), version
                assert SurrealDBConnectionManager.get_status() == "connected"
                start = len(events.seen)

                proxy.cut()
                await events.until("connected", start)

                assert _collapsed(events.names(start)) == ["reconnecting", "connected"]
                assert await _client.query(client, "RETURN 7;") == 7
                assert await SurrealDBConnectionManager.get_client() is client
                assert SurrealDBConnectionManager.get_status() == "connected"
            finally:
                events.close()
                await SurrealDBConnectionManager.unset_connection()

    async def test_a_give_up_sends_reconnecting_errors_then_disconnected_and_nothing_from_the_refused_client(
        self,
    ) -> None:
        async with CuttableProxy() as proxy:
            SurrealDBConnectionManager.set_connection(proxy.url("ws"), "root", "root", "ns", "db", reconnect=_FAST)
            events = _Events()
            try:
                client = await SurrealDBConnectionManager.get_client()
                sdk_errors: list[BaseException] = []
                client.subscribe("error", sdk_errors.append)
                start = len(events.seen)
                proxy.refuse()
                proxy.cut()
                await events.until("disconnected", start)

                names = events.names(start)
                assert names[0] == "reconnecting" and names[-1] == "disconnected"
                assert set(names[1:-1]) == {"error"} and len(names) - 2 == _FAST.attempts
                errors = [args[0] for event, args, _ in events.seen[start:] if event == "error"]
                assert all(isinstance(error, surreal_orm_lite.SurrealORMError) for error in errors)
                assert all(error.__cause__ is not None for error in errors)
                assert _client.is_retired(client)
                assert SurrealDBConnectionManager.get_status() == "disconnected"
                assert len(sdk_errors) == len(errors) + 1, "the give-up's own error comes after the refusal"

                # AC-25: the SDK's renewal timer of the refused client fires (renew_access=True) and fails against the
                # refusal; its error is the SDK's, never the listeners'. Called directly (a private SDK method, test
                # only): after a give-up the SDK has no socket, so its timer would not start a renewal by itself.
                after = len(events.seen)
                emitted = len(sdk_errors)
                await client._renew()
                assert len(sdk_errors) == emitted + 1
                assert events.names(after) == []

                proxy.accept()
                fresh = await SurrealDBConnectionManager.get_client()
                assert fresh is not client
                assert _collapsed(events.names(after)) == ["connecting", "connected"]
            finally:
                events.close()
                await SurrealDBConnectionManager.unset_connection()

    async def test_a_raising_and_an_async_listener_leave_the_connection_working(self, caplog: pytest.LogCaptureFixture) -> None:
        ran: list[str] = []
        done = asyncio.Event()

        def raising() -> None:
            raise RuntimeError("listener bug")

        async def coroutine(version: str) -> None:
            await asyncio.sleep(0)
            ran.append(version)
            done.set()

        async with CuttableProxy() as proxy:
            SurrealDBConnectionManager.set_connection(proxy.url("ws"), "root", "root", "ns", "db", reconnect=_FAST)
            events = _Events("connected")
            unsubscribers = [
                SurrealDBConnectionManager.on("reconnecting", raising),
                SurrealDBConnectionManager.on("connected", coroutine),
            ]
            try:
                client = await SurrealDBConnectionManager.get_client()
                await asyncio.wait_for(done.wait(), 5)
                done.clear()
                start = len(events.seen)
                with caplog.at_level("ERROR", logger="surreal_orm_lite.connection_manager"):
                    proxy.cut()
                    await events.until("connected", start)
                    await asyncio.wait_for(done.wait(), 5)

                assert "listener bug" in caplog.text
                assert len(ran) >= 2 and all(isinstance(version, str) for version in ran)
                assert await _client.query(client, "RETURN 8;") == 8
                assert await SurrealDBConnectionManager.get_client() is client
            finally:
                for unsubscribe in unsubscribers:
                    unsubscribe()
                events.close()
                await SurrealDBConnectionManager.unset_connection()

    async def test_unsubscribed_listeners_receive_nothing(self) -> None:
        async with CuttableProxy() as proxy:
            SurrealDBConnectionManager.set_connection(proxy.url("ws"), "root", "root", "ns", "db", reconnect=_FAST)
            events = _Events()
            gone = _Events()
            gone.close()
            try:
                await SurrealDBConnectionManager.get_client()
                start = len(events.seen)
                proxy.cut()
                await events.until("connected", start)
                assert gone.seen == []
            finally:
                events.close()
                await SurrealDBConnectionManager.unset_connection()

    async def test_listeners_registered_before_any_client_hear_a_client_of_another_loop(self) -> None:
        async with CuttableProxy() as proxy:
            SurrealDBConnectionManager.set_connection(proxy.url("ws"), "root", "root", "ns", "db", reconnect=_FAST)
            events = _Events()
            assert SurrealDBConnectionManager._cached_client() is None
            outcome: list[Any] = []

            async def on_another_loop() -> None:
                client = await SurrealDBConnectionManager.get_client()
                try:
                    outcome.append(await _client.query(client, "RETURN 9;"))
                    outcome.append(SurrealDBConnectionManager.get_status())
                finally:
                    await SurrealDBConnectionManager.close_connection()

            try:
                thread = threading.Thread(target=lambda: asyncio.run(on_another_loop()))
                thread.start()
                await asyncio.to_thread(thread.join, 30)
                assert not thread.is_alive()

                assert outcome == [9, "connected"]
                assert SurrealDBConnectionManager.get_status() == "disconnected", "this loop has no client"
                other = [(event, ident) for event, _, ident in events.seen]
                assert _collapsed([event for event, _ in other])[:2] == ["connecting", "connected"]
                assert {ident for _, ident in other} == {thread.ident}
            finally:
                events.close()
                await SurrealDBConnectionManager.unset_connection()

    async def test_the_stored_session_changes_reach_the_listeners_once_each(self) -> None:
        async with _exchange_server("ws", reconnect=_FAST) as (_proxy, _client_, _refreshable):
            events = _Events("auth")

            await _record_user(store=True)
            stored = _stored()
            assert [args for _, args, _ in events.seen] == [(stored,)]
            SurrealDBConnectionManager.clear_session()

            assert [args for _, args, _ in events.seen] == [(stored,), (None,)]
            events.close()

    @pytest.mark.parametrize("scheme", ["ws", "http"])
    async def test_a_signin_exchange_and_an_ephemeral_client_send_no_status_event(self, scheme: str) -> None:
        async with _exchange_server(scheme, reconnect=_FAST) as (_proxy, _client_, _refreshable):
            events = _Events(*_STATUS_EVENTS, "error")

            await _record_user(store=False)
            async with SurrealDBConnectionManager.ephemeral_client() as other:
                assert other is not await SurrealDBConnectionManager.get_client()  # opened: anonymous, nothing to ask

            assert events.names() == []
            assert SurrealDBConnectionManager.get_status() == "connected"
            events.close()

    async def test_get_status_over_http_is_connected_once_a_client_is_cached(self) -> None:
        async with _exchange_server("http") as (_proxy, client, _refreshable):
            events = _Events(*_STATUS_EVENTS)
            assert SurrealDBConnectionManager.get_status() == "connected"
            await SurrealDBConnectionManager.close_connection()
            assert SurrealDBConnectionManager.get_status() == "disconnected"
            assert events.names() == [], "an HTTP client has no status events"
            events.close()


# ==================== refresh_tokens() and revoke_tokens() (E2E) ====================


def _requests_sent(proxy: CuttableProxy, method: str) -> int:
    """How many *method* requests every connection the proxy carried sent."""
    return sum(log.methods().count(method) for log in proxy.log)


def _authenticated_with(monkeypatch: pytest.MonkeyPatch, client: Any) -> list[str]:
    """The tokens *client* is authenticated with from now on, in order."""
    tokens: list[str] = []
    authenticate = client.authenticate

    def recording(token: str) -> Any:
        tokens.append(token)
        return authenticate(token)

    monkeypatch.setattr(client, "authenticate", recording)
    return tokens


async def _refused_refresh(spent: AuthTokens) -> None:
    """*spent*'s refresh token is refused by the server."""
    with pytest.raises(SurrealDbAuthenticationError):
        await SurrealDBConnectionManager.signin(access=_EXCHANGE_ACCESS, refresh=spent.refresh, store=False)


@pytest.mark.usefixtures("no_session")
class TestTokenOperationsE2E:
    """AC-13, AC-22: ``refresh_tokens()`` rotates the stored pair once, whatever the number of callers and event loops;
    ``revoke_tokens()`` revokes it and keeps the session; neither sends anything when it cannot act."""

    @pytest.mark.parametrize("scheme", ["ws", "http"])
    async def test_refresh_tokens_rotates_the_pair_and_keeps_the_identity(
        self, monkeypatch: pytest.MonkeyPatch, scheme: str
    ) -> None:
        async with _exchange_server(scheme) as (proxy, client, refreshable):
            if not refreshable:
                pytest.skip("refresh tokens need SurrealDB 3.x")
            first = await _signup_stored()
            who = await _client.query(client, _WHO)
            events = _auth_events()
            tokens = _authenticated_with(monkeypatch, client)

            renewed = await SurrealDBConnectionManager.refresh_tokens()

            assert renewed.refresh is not None and renewed.refresh != first.refresh
            assert renewed.access != first.access
            assert _stored() == renewed
            assert events == [renewed]
            assert tokens == [renewed.access]
            assert await SurrealDBConnectionManager.get_client() is client
            assert await _client.query(client, _WHO) == who
            assert _sdk_refresh_token(client) is None
            if scheme == "ws":
                assert _requests_sent(proxy, "refresh") == 1
                assert "refresh" not in proxy.log[0].methods(), "the shared client never spends the token"
            await _refused_refresh(first)

    @pytest.mark.parametrize("scheme", ["ws", "http"])
    async def test_revoke_tokens_forgets_the_refresh_token_and_keeps_the_session(self, scheme: str) -> None:
        async with _exchange_server(scheme) as (proxy, client, refreshable):
            if not refreshable:
                pytest.skip("refresh tokens need SurrealDB 3.x")
            first = await _signup_stored()
            who = await _client.query(client, _WHO)
            events = _auth_events()

            assert await SurrealDBConnectionManager.revoke_tokens() is None

            assert SurrealDBConnectionManager.get_refresh_token() is None
            assert SurrealDBConnectionManager.get_session_token() == first.access
            assert events == [AuthTokens(first.access, None)]
            assert await _client.query(client, _WHO) == who
            if scheme == "ws":
                assert _requests_sent(proxy, "revoke") == 1
                assert "revoke" not in proxy.log[0].methods()
            await _refused_refresh(first)
            with pytest.raises(SurrealDbAuthenticationError, match="No refresh token is stored"):
                await SurrealDBConnectionManager.refresh_tokens()

    async def test_concurrent_refreshes_on_two_loops_spend_the_token_once(self) -> None:
        async with _exchange_server("ws") as (proxy, _shared, refreshable):
            if not refreshable:
                pytest.skip("refresh tokens need SurrealDB 3.x")
            await _signup_stored()
            events = _auth_events()
            first = asyncio.ensure_future(SurrealDBConnectionManager.refresh_tokens())
            second = asyncio.ensure_future(SurrealDBConnectionManager.refresh_tokens())
            await asyncio.sleep(0)  # both start: the first owns the renewal, the second waits for it
            pending = _renewing()
            assert pending is not None
            other_loop: list[Any] = []

            def on_another_loop() -> None:
                try:
                    other_loop.append(asyncio.run(SurrealDBConnectionManager.refresh_tokens()))
                except BaseException as exc:  # reported by the assertion below
                    other_loop.append(exc)

            thread = threading.Thread(target=on_another_loop)
            thread.start()
            # This loop is held (a blocking wait) until the other loop's call waits on the same renewal too.
            deadline = asyncio.get_running_loop().time() + 5
            while len(getattr(pending, "_done_callbacks", ())) < 2 and thread.is_alive():
                assert asyncio.get_running_loop().time() < deadline, "the other loop never waited"
                threading.Event().wait(0.005)
            results = [await first, await second]
            await asyncio.to_thread(thread.join, 10)

            assert results + other_loop == [results[0]] * 3
            assert _requests_sent(proxy, "refresh") == 1
            assert _stored() == results[0]
            assert events == [results[0]]

    async def test_after_reconnect_refresh_tokens_works_from_the_new_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async with _exchange_server("ws") as (proxy, client, refreshable):
            if not refreshable:
                pytest.skip("refresh tokens need SurrealDB 3.x")
            await _signup_stored()
            who = await _client.query(client, _WHO)
            await SurrealDBConnectionManager.reconnect()
            new = await SurrealDBConnectionManager.get_client()
            assert new is not client
            tokens = _authenticated_with(monkeypatch, new)

            renewed = await SurrealDBConnectionManager.refresh_tokens()

            assert _stored() == renewed
            assert tokens == [renewed.access]
            assert await _client.query(new, _WHO) == who
            assert _requests_sent(proxy, "refresh") == 1

    @pytest.mark.parametrize("operation", ["refresh_tokens", "revoke_tokens"])
    @pytest.mark.parametrize("session", ["none", "system-user"])
    async def test_without_a_refresh_token_nothing_is_sent(self, operation: str, session: str) -> None:
        """Every line."""
        async with _exchange_server("ws") as (proxy, _shared, _refreshable):
            if session == "system-user":
                await SurrealDBConnectionManager.signin(
                    username=_EXCHANGE_USER, password=_EXCHANGE_PASSWORD, namespace="ns", database="db"
                )
                assert SurrealDBConnectionManager.get_session_token() is not None
            stored = _stored()
            connections = proxy.connections
            with pytest.raises(SurrealDbAuthenticationError, match="No refresh token is stored"):
                await getattr(SurrealDBConnectionManager, operation)()
            assert proxy.connections == connections, "nothing is opened"
            assert _requests_sent(proxy, "refresh") == _requests_sent(proxy, "revoke") == 0
            assert _stored() == stored

    @pytest.mark.parametrize("operation", ["refresh_tokens", "revoke_tokens"])
    async def test_a_server_without_refresh_tokens_refuses_before_sending(self, operation: str) -> None:
        async with _exchange_server("ws") as (proxy, _shared, refreshable):
            if refreshable:
                pytest.skip("this server issues refresh tokens (SurrealDB 3.x)")
            tokens = await SurrealDBConnectionManager.signup(
                access=_EXCHANGE_ACCESS,
                variables={"email": f"{uuid4().hex}@example.test", "pass": _EXCHANGE_PASSWORD},
                store=False,
            )
            await SurrealDBConnectionManager.authenticate(tokens.access, refresh="not-a-refresh-token")
            stored = _stored()
            with pytest.raises(SurrealDbAuthenticationError) as caught:
                await getattr(SurrealDBConnectionManager, operation)()
            assert isinstance(caught.value.__cause__, _sdk.UnavailableFeatureError)
            assert _requests_sent(proxy, "refresh") == _requests_sent(proxy, "revoke") == 0
            assert _stored() == stored


# ==================== HTTP 401: one replay (unit) ====================


def _http_401() -> BaseException:
    return _sdk.HttpStatusError(401, "There was a problem with authentication", "http://127.0.0.1:9/rpc")


class _Refusing:
    """A shared HTTP client as the frontier sees it: answers 401 to the first ``refusals`` requests, then ``"ran"``;
    records the token each request was made with and what it was authenticated with."""

    _orm_state: Any

    def __init__(self, *, refusals: int = 0, token: str | None = None) -> None:
        self.refusals = refusals
        self.token = token
        self.made: list[str | None] = []
        self.authenticated: list[str] = []
        self.refused_tokens: set[str] = set()
        #: What happens during the next calls of ``authenticate()``, one per call, after the token is set (another
        #: task's identity call landing while this one waits for the server).
        self.during_authenticate: list[Any] = []
        self.closed = False

    async def run(self) -> str:
        self.made.append(self.token)
        if self.refusals:
            self.refusals -= 1
            raise _http_401()
        return "ran"

    async def authenticate(self, token: str) -> None:
        self.token = token
        if self.during_authenticate:
            self.during_authenticate.pop(0)()
        if token in self.refused_tokens:
            raise _sdk.ServerError("NotAllowed", "There was a problem with authentication")
        self.authenticated.append(token)

    async def close(self) -> None:
        self.closed = True


class _ReplayOwner:
    """A :class:`~surreal_orm_lite._client.GuardOwner` that answers every 401 with ``target`` (or raises it)."""

    def __init__(self, target: Any) -> None:
        self.target = target
        self.asked: list[Any] = []

    async def _http_refused(self, client: Any, state: Any, refused: SurrealDbConnectionError) -> Any:
        self.asked.append((client, refused))
        if isinstance(self.target, BaseException):
            raise self.target
        return self.target


def _with_state(client: Any, owner: Any, *, renew_access: bool = True, kind: Any = "configured") -> Any:
    state = _client.ClientState(epoch=0, owner=owner, renew_access=renew_access)
    state.kind = kind
    client._orm_state = state
    return state


class TestHttp401ReplayUnit:
    """AC-9 (frontier): a request a shared HTTP client sent and the server refused with 401 is made once more, on the
    client its owner gives; never twice, never without ``renew_access``, never for another status."""

    async def test_a_refused_request_is_made_once_more_on_the_owners_client(self) -> None:
        old, new = _Refusing(refusals=1), _Refusing()
        owner = _ReplayOwner(new)
        _with_state(old, owner)
        assert await _client._sdk_call(old, lambda c: c.run()) == "ran"
        assert len(old.made) == 1 and len(new.made) == 1
        assert owner.asked[0][0] is old
        refused = owner.asked[0][1]
        assert isinstance(refused, SurrealDbConnectionError) and refused.retryable is False
        assert _client.in_flight(old) == _client.in_flight(new) == 0

    async def test_a_second_refusal_is_raised(self) -> None:
        old, new = _Refusing(refusals=1), _Refusing(refusals=1)
        owner = _ReplayOwner(new)
        _with_state(old, owner)
        _with_state(new, owner)
        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client._sdk_call(old, lambda c: c.run())
        assert caught.value.retryable is False and caught.value.may_have_run is False
        assert len(owner.asked) == 1, "the replay is never replayed"

    @pytest.mark.parametrize("case", ["no-owner-answer", "renew_access=False", "no-state", "owner-gone"])
    async def test_without_a_client_to_replay_on_the_refusal_is_raised(self, case: str) -> None:
        client = _Refusing(refusals=1)
        owner = _ReplayOwner(None if case == "no-owner-answer" else _Refusing())
        if case != "no-state":
            _with_state(client, owner, renew_access=case != "renew_access=False")
        if case == "owner-gone":
            client._orm_state._owner = lambda: None
        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client._sdk_call(client, lambda c: c.run())
        assert caught.value.retryable is False and caught.value.may_have_run is False
        assert isinstance(caught.value.__cause__, _sdk.HttpStatusError)
        assert len(client.made) == 1
        assert len(owner.asked) == (1 if case == "no-owner-answer" else 0)

    @pytest.mark.parametrize("status", [403, 500, 503])
    async def test_another_status_is_never_replayed(self, status: int) -> None:
        owner = _ReplayOwner(_Refusing())
        client = _Refusing()
        _with_state(client, owner)

        async def failing(c: Any) -> None:
            raise _sdk.HttpStatusError(status, "", "http://127.0.0.1:9/rpc")

        with pytest.raises(SurrealDbConnectionError):
            await _client._sdk_call(client, failing)
        assert owner.asked == []

    async def test_what_the_owner_raises_is_raised(self) -> None:
        client = _Refusing(refusals=1)
        failure = SurrealDbConnectionError("could not reopen")
        owner = _ReplayOwner(failure)  # the state keeps a weak reference only
        _with_state(client, owner)
        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client._sdk_call(client, lambda c: c.run())
        assert caught.value is failure


@pytest_asyncio.fixture(loop_scope="function")
async def http_shared(unset_default: None, no_session: None) -> AsyncIterator[Any]:
    """The default connection on an HTTP address nothing listens on; installs a :class:`_Refusing` client as this
    loop's shared client, with its state and stamp, and returns it."""
    SurrealDBConnectionManager.set_connection("http://127.0.0.1:9/rpc", "owner", "pw", "ns", "db")
    default = default_connection_class()
    clients = vars(default)[_P + "clients"]

    def install(kind: resilience.StampKind, *, refusals: int = 1, access: str | None = None, renew: bool = True) -> Any:
        client = _Refusing(refusals=refusals, token=access)
        _with_state(client, default, renew_access=renew, kind=None)
        clients[asyncio.get_running_loop()] = client
        SurrealDBConnectionManager._stamp_identity(client, replayable=kind != "unstored", kind=kind, access=access)
        return client

    yield install


def _replacements(monkeypatch: pytest.MonkeyPatch, *, hold: asyncio.Event | None = None, kind: Any = "configured") -> list[Any]:
    """Replace the default connection's ``_connect_for_loop`` by one that publishes a new :class:`_Refusing` client
    (stamped *kind*, after *hold* is set); the list of the clients it built."""
    default = default_connection_class()
    built: list[Any] = []

    async def connect_for_loop(cls: Any, loop: Any, still_wanted: Any = None, *, replacing: Any = None) -> Any:
        if hold is not None:
            await hold.wait()
        client = _Refusing()
        _with_state(client, default, kind=None)
        built.append((client, replacing))
        vars(default)[_P + "clients"][loop] = client
        SurrealDBConnectionManager._stamp_identity(client, replayable=True, kind=kind, access=_A)
        return client

    monkeypatch.setattr(default, "_connect_for_loop", classmethod(connect_for_loop))
    return built


@pytest.mark.usefixtures("http_shared")
class TestHttp401Unit:
    """AC-9: the connection manager's answer to a 401, by what it put on the refused client."""

    async def test_the_configured_identity_is_replayed_on_one_new_client(
        self, http_shared: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        hold = asyncio.Event()
        built = _replacements(monkeypatch, hold=hold)
        old = http_shared("configured", refusals=3)
        calls = [asyncio.ensure_future(_client._sdk_call(old, lambda c: c.run())) for _ in range(3)]
        for _ in range(10):
            await asyncio.sleep(0)
        hold.set()

        assert await asyncio.gather(*calls) == ["ran"] * 3

        assert len(built) == 1, "one replacement for every request refused on the client"
        new, replacing = built[0]
        assert replacing is old
        assert len(new.made) == 3
        assert _cached() is new
        await asyncio.sleep(0.1)
        assert old.closed, "the refused client is closed once idle"

    async def test_a_later_refusal_on_the_replaced_client_uses_the_same_new_client(
        self, http_shared: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        built = _replacements(monkeypatch)
        old = http_shared("configured", refusals=2)
        assert await _client._sdk_call(old, lambda c: c.run()) == "ran"
        assert await _client._sdk_call(old, lambda c: c.run()) == "ran"
        assert len(built) == 1

    async def test_a_failed_replacement_is_raised_and_tried_again_by_the_next_refusal(
        self, http_shared: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        default = default_connection_class()
        attempts: list[int] = []

        async def failing(cls: Any, loop: Any, still_wanted: Any = None, *, replacing: Any = None) -> Any:
            attempts.append(1)
            error = SurrealDbConnectionError("Can't connect to the database.")
            error.retryable = False
            raise error

        monkeypatch.setattr(default, "_connect_for_loop", classmethod(failing))
        old = http_shared("configured", refusals=2)
        for _ in range(2):
            with pytest.raises(SurrealDbConnectionError, match="Can't connect"):
                await _client._sdk_call(old, lambda c: c.run())
        assert len(attempts) == 2
        assert _cached() is old and not old.closed

    async def test_a_client_no_longer_cached_is_not_replayed(self, http_shared: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        built = _replacements(monkeypatch)
        old = http_shared("configured")
        vars(default_connection_class())[_P + "clients"].pop(asyncio.get_running_loop())
        with pytest.raises(SurrealDbConnectionError):
            await _client._sdk_call(old, lambda c: c.run())
        assert built == []

    async def test_a_replacement_that_comes_back_as_another_identity_is_not_replayed(
        self, http_shared: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        built = _replacements(monkeypatch, kind="stored")
        old = http_shared("configured")
        with pytest.raises(SurrealDbConnectionError):
            await _client._sdk_call(old, lambda c: c.run())
        assert len(built) == 1 and built[0][0].made == []
        assert _cached() is built[0][0], "the new client is kept: it runs as the connection's identity"

    async def test_an_unstored_identity_is_never_replayed(self, http_shared: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        built = _replacements(monkeypatch)
        client = http_shared("unstored", access=_A)
        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client._sdk_call(client, lambda c: c.run())
        assert caught.value.retryable is False and caught.value.may_have_run is False
        assert built == [] and client.authenticated == []

    async def test_without_renew_access_nothing_is_replayed(self, http_shared: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        built = _replacements(monkeypatch)
        client = http_shared("configured", renew=False)
        with pytest.raises(SurrealDbConnectionError):
            await _client._sdk_call(client, lambda c: c.run())
        assert built == []

    async def test_a_stored_session_without_a_refresh_token_is_not_replayed_and_kept(
        self, http_shared: Any, fake_refresher: Any
    ) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange")))
        SurrealDBConnectionManager._set_stored(AuthTokens(_A, None))
        client = http_shared("stored", access=_A)
        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client._sdk_call(client, lambda c: c.run())
        assert caught.value.retryable is False and caught.value.may_have_run is False
        assert refresher.calls == [] and client.authenticated == []
        assert _stored() == AuthTokens(_A, None), "only the reconnect replay forgets a session"


# ==================== Stored-session renewal on refusal (unit) ====================


_A_PAIR = AuthTokens(_A, "refresh-a")
_A_NEW = AuthTokens(_A_RENEWED, "refresh-a2")
_B_PAIR = AuthTokens(_B, "refresh-b")


def _bob_signs_in_on(client: Any) -> None:
    """Another task's ``authenticate(_B, refresh=…)`` on this loop lands: *client* carries, stores and is stamped
    with Bob's session."""
    client.token = _B
    SurrealDBConnectionManager._set_stored(_B_PAIR)
    SurrealDBConnectionManager._stamp_identity(client, replayable=True, kind="stored", access=_B)


def _bob_stored_elsewhere() -> None:
    """Another event loop stores Bob's session: this loop's client is not touched."""
    SurrealDBConnectionManager._set_stored(_B_PAIR)


def _renewal_storing_bob(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Replace ``_renew_stored`` by one that hands back Alice's renewed pair while Bob's session gets stored on
    another event loop as it returns; the pairs it was asked to renew."""
    asked: list[Any] = []

    async def renew(cls: Any, spent: AuthTokens) -> AuthTokens:
        asked.append(spent)
        await asyncio.sleep(0)
        _bob_stored_elsewhere()
        return _A_NEW

    monkeypatch.setattr(default_connection_class(), "_renew_stored", classmethod(renew))
    return asked


def _revocation_in_progress() -> Any:
    """A revocation of the stored refresh token in progress, as ``revoke_tokens()`` holds it."""
    revocation: concurrent.futures.Future[Any] = concurrent.futures.Future()
    revocation.set_running_or_notify_cancel()
    setattr(default_connection_class(), _P + "renewing", revocation)
    return revocation


def _end_revocation(revocation: Any) -> None:
    """The revocation of :func:`_revocation_in_progress` succeeds: the refresh token is forgotten."""
    SurrealDBConnectionManager._set_stored(AuthTokens(_A, None), expected=_A_PAIR, ending=revocation)
    revocation.set_exception(SurrealDbAuthenticationError(connection_manager._REVOKED_TEXT))


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.usefixtures("http_shared")
class TestHttp401StoredUnit:
    """AC-7 (HTTP leg): a stored session refused with 401 is renewed with its refresh token, then the request made
    once more; when it cannot be, the v0.50.0 401 error is raised, chained to why, and the session is kept."""

    async def test_the_stored_session_is_renewed_then_the_request_replayed(self, http_shared: Any, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(_sdk.Tokens(_A_NEW.access, _A_NEW.refresh)))
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        client = http_shared("stored", access=_A)
        events = _auth_events()

        assert await _client._sdk_call(client, lambda c: c.run()) == "ran"

        assert [_pair(tokens) for tokens in refresher.calls] == [_pair(_A_PAIR)]
        assert client.made == [_A, _A_RENEWED] and client.authenticated == [_A_RENEWED]
        assert _stored() == _A_NEW and events == [_A_NEW]
        stamp = SurrealDBConnectionManager._identity_of(client)
        assert stamp is not None and stamp.kind == "stored"

    async def test_a_session_another_task_renewed_is_taken_without_an_exchange(
        self, http_shared: Any, fake_refresher: Any
    ) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange")))
        SurrealDBConnectionManager._set_stored(_A_NEW)
        client = http_shared("stored", access=_A)  # still sends the previous access token
        client.token = _A

        assert await _client._sdk_call(client, lambda c: c.run()) == "ran"

        assert refresher.calls == []
        assert client.authenticated == [_A_RENEWED]

    async def test_a_revocation_in_progress_raises_the_401_error_and_keeps_the_session(
        self, http_shared: Any, fake_refresher: Any
    ) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange")))
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        client = http_shared("stored", access=_A)
        revocation = _revocation_in_progress()
        call = asyncio.ensure_future(_client._sdk_call(client, lambda c: c.run()))
        await _settle()
        assert not call.done(), "the replay waits for the revocation"
        _end_revocation(revocation)

        with pytest.raises(SurrealDbConnectionError) as caught:
            await call

        assert caught.value.retryable is False and caught.value.may_have_run is False
        assert isinstance(caught.value.__cause__, SurrealDbAuthenticationError)
        assert str(caught.value.__cause__) == connection_manager._REVOKED_TEXT
        assert refresher.calls == [] and client.made == [_A] and client.authenticated == []
        assert _stored() == AuthTokens(_A, None), "the 401 replay never forgets the session"

    async def test_a_refused_renewal_raises_the_401_error_from_it(self, http_shared: Any, fake_refresher: Any) -> None:
        fake_refresher(_FakeRefresher(_sdk.ServerError("NotAllowed", "There was a problem with authentication")))
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        client = http_shared("stored", access=_A)
        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client._sdk_call(client, lambda c: c.run())
        assert caught.value.retryable is False and caught.value.may_have_run is False
        assert isinstance(caught.value.__cause__, SurrealDbAuthenticationError)
        assert _stored() == AuthTokens(_A, None), "the renewal forgot the refused refresh token, not the session"

    async def test_a_renewal_that_lost_its_connection_is_raised_with_nothing_run(
        self, http_shared: Any, fake_refresher: Any
    ) -> None:
        fake_refresher(_FakeRefresher(_sdk.ConnectionUnavailableError("the connection is gone")))
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        client = http_shared("stored", access=_A)
        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client._sdk_call(client, lambda c: c.run())
        assert caught.value.may_have_run is False, "a 401 means nothing ran"
        assert caught.value.__cause__ is not None and not isinstance(caught.value.__cause__, _sdk.HttpStatusError)
        assert _stored() == _A_PAIR, "the pair is kept"

    async def test_a_renewed_token_the_client_refuses_raises_the_401_error(self, http_shared: Any, fake_refresher: Any) -> None:
        fake_refresher(_FakeRefresher(_sdk.Tokens(_A_NEW.access, _A_NEW.refresh)))
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        client = http_shared("stored", access=_A)
        client.refused_tokens.add(_A_RENEWED)
        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client._sdk_call(client, lambda c: c.run())
        assert isinstance(caught.value.__cause__, _sdk.ServerError)
        assert client.token == _A, "the client's token is put back"
        assert client.made == [_A]

    async def test_another_identity_stored_meanwhile_is_not_put_on_the_client(
        self, http_shared: Any, fake_refresher: Any
    ) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange")))
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        client = http_shared("stored", access=_A)
        bob = AuthTokens(_B, "refresh-b")
        SurrealDBConnectionManager._set_stored(bob)
        with pytest.raises(SurrealDbConnectionError):
            await _client._sdk_call(client, lambda c: c.run())
        assert refresher.calls == [] and client.authenticated == []
        assert _stored() == bob

    @pytest.mark.parametrize("where", ["this-loop", "another-loop", "as-the-renewal-returns"])
    async def test_another_identity_set_during_the_renewal_is_not_replaced_nor_replayed_as(
        self, http_shared: Any, fake_refresher: Any, monkeypatch: pytest.MonkeyPatch, where: str
    ) -> None:
        client = http_shared("stored", access=_A)
        if where == "as-the-renewal-returns":
            asked = _renewal_storing_bob(monkeypatch)
        else:
            landing = (lambda: _bob_signs_in_on(client)) if where == "this-loop" else _bob_stored_elsewhere
            fake_refresher(_FakeRefresher(_sdk.Tokens(_A_NEW.access, _A_NEW.refresh), before_answer=landing))
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        before = SurrealDBConnectionManager._identity_of(client)

        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client._sdk_call(client, lambda c: c.run())

        assert caught.value.retryable is False and caught.value.may_have_run is False
        assert client.made == [_A], "the request made for Alice is not made again as anyone"
        assert client.authenticated == []
        assert _stored() == _B_PAIR
        stamp = SurrealDBConnectionManager._identity_of(client)
        if where == "this-loop":
            assert client.token == _B and stamp is not None and stamp != before
            assert client._orm_state.expected == resilience.key_hash(resilience.identity_key(_B))
        else:
            assert client.token == _A and stamp == before, "the client is left as it was"
        if where == "as-the-renewal-returns":
            assert asked == [_A_PAIR]

    @pytest.mark.parametrize("landing", ["after-ours", "before-ours", "another-loop"])
    async def test_another_identity_set_during_the_authentication_is_not_replayed_as(
        self, http_shared: Any, fake_refresher: Any, landing: str
    ) -> None:
        client = http_shared("stored", access=_A)

        def bob_in_flight() -> None:
            client.token = _B  # Bob's authenticate() was sent before Alice's renewed token: it answers during it

        fake_refresher(
            _FakeRefresher(
                _sdk.Tokens(_A_NEW.access, _A_NEW.refresh), before_answer=bob_in_flight if landing == "before-ours" else None
            )
        )
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        before = SurrealDBConnectionManager._identity_of(client)

        def bob_answered() -> None:
            SurrealDBConnectionManager._set_stored(_B_PAIR)
            SurrealDBConnectionManager._stamp_identity(client, replayable=True, kind="stored", access=_B)

        client.during_authenticate.append(
            {
                "after-ours": lambda: _bob_signs_in_on(client),
                "before-ours": bob_answered,
                "another-loop": _bob_stored_elsewhere,
            }[landing]
        )

        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client._sdk_call(client, lambda c: c.run())

        assert caught.value.retryable is False and caught.value.may_have_run is False
        assert client.made == [_A], "the request made for Alice is not made again as anyone"
        assert _stored() == _B_PAIR
        stamp = SurrealDBConnectionManager._identity_of(client)
        assert stamp is not None
        if landing == "another-loop":
            assert client.token == _A, "Alice's previous token is put back on the client it was on"
            assert stamp == before
        else:
            assert client.token == _B, "Bob's token, put on the client by his own call, stays"
            assert stamp != before
            assert client._orm_state.expected == resilience.key_hash(resilience.identity_key(_B))

    async def test_the_same_identity_stored_during_the_renewal_is_replayed_with_the_stored_token(
        self, http_shared: Any, fake_refresher: Any
    ) -> None:
        signed_in_again = AuthTokens(_A_RENEWED, "refresh-again")
        third = _record_token(ID="user:alice", exp=12000, iat=11000, nbf=11000, jti="third")
        fake_refresher(
            _FakeRefresher(
                _sdk.Tokens(third, "refresh-a3"),
                before_answer=lambda: SurrealDBConnectionManager._set_stored(signed_in_again),
            )
        )
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        client = http_shared("stored", access=_A)

        assert await _client._sdk_call(client, lambda c: c.run()) == "ran"

        assert client.authenticated == [_A_RENEWED], "the stored token, not the exchange's that was not stored"
        assert client.made == [_A, _A_RENEWED]
        assert _stored() == signed_in_again


@pytest.mark.usefixtures("scripted")
class TestStoredRenewalAtReconnectUnit:
    """AC-7 (WebSocket leg): after a reconnect, a stored session the server refuses is renewed with its refresh
    token and put back before any request; when it cannot be, it is forgotten by the access token the server refused,
    so a pair rotated since stays."""

    def _reconnected(self) -> tuple[_ScriptedWs, Any]:
        client, state = _shared("stored", _A)
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        client.refused.add(_A)
        client._set_status("reconnecting")
        _noted(client, None)
        return client, state

    async def test_the_refused_session_is_renewed_and_put_back_before_the_request(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(_sdk.Tokens(_A_NEW.access, _A_NEW.refresh)))
        client, state = self._reconnected()

        assert await _client.query(client, "RETURN 1;") == 1

        assert [_pair(tokens) for tokens in refresher.calls] == [_pair(_A_PAIR)]
        assert [(method, first) for method, first, _, _ in client.requests if method == "authenticate"] == [
            ("authenticate", _A),
            ("authenticate", _A_RENEWED),
        ]
        assert client.data_requests()[-1] == "query"
        assert _stored() == _A_NEW
        assert state.checked == 1 and state.kind == "stored"
        assert not _client.is_retired(client) and _cached() is client

    async def test_without_renew_access_the_session_is_forgotten_without_an_exchange(
        self, fake_refresher: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange")))
        monkeypatch.setattr(default_connection_class(), _P + "renew_access", False)
        client, _ = self._reconnected()
        with pytest.raises(SurrealDbAuthenticationError, match="stored session was refused"):
            await _client.query(client, "RETURN 1;")
        assert refresher.calls == []
        assert _stored() is None
        assert _client.is_retired(client)

    async def test_a_revocation_in_progress_forgets_the_session_it_left(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange")))
        client, _ = self._reconnected()
        revocation = _revocation_in_progress()
        request = asyncio.ensure_future(_client.query(client, "RETURN 1;"))
        await _settle()
        assert not request.done(), "the check waits for the revocation"
        _end_revocation(revocation)

        with pytest.raises(SurrealDbAuthenticationError) as caught:
            await request

        assert str(caught.value) == connection_manager._STORED_REFUSED_TEXT
        assert str(caught.value.__cause__) == connection_manager._REVOKED_TEXT
        assert refresher.calls == []
        assert _stored() is None, "forgotten by the refused access token, whatever its refresh token now"
        assert _client.is_retired(client) and _cached() is None

    async def test_a_pair_rotated_meanwhile_survives_the_refusal(self, fake_refresher: Any) -> None:
        rotated = AuthTokens(_A_RENEWED, "rotated-by-another-loop")
        fake_refresher(
            _FakeRefresher(
                _sdk.ServerError("NotAllowed", "There was a problem with authentication"),
                before_answer=lambda: SurrealDBConnectionManager._set_stored(rotated),
            )
        )
        client, _ = self._reconnected()
        with pytest.raises(SurrealDbAuthenticationError, match="stored session was refused"):
            await _client.query(client, "RETURN 1;")
        assert _stored() == rotated
        assert _client.is_retired(client)

    async def test_a_refused_renewal_forgets_the_session(self, fake_refresher: Any) -> None:
        fake_refresher(_FakeRefresher(_sdk.ServerError("NotAllowed", "There was a problem with authentication")))
        client, _ = self._reconnected()
        with pytest.raises(SurrealDbAuthenticationError) as caught:
            await _client.query(client, "RETURN 1;")
        assert isinstance(caught.value.__cause__, SurrealDbAuthenticationError)
        assert _stored() is None

    async def test_a_renewal_that_lost_its_connection_decides_nothing_and_keeps_the_pair(self, fake_refresher: Any) -> None:
        answers: list[Any] = [
            _sdk.ConnectionUnavailableError("the connection is gone"),
            _sdk.Tokens(_A_NEW.access, _A_NEW.refresh),
        ]
        refresher = _FakeRefresher(None)

        async def refresh(tokens: Any) -> Any:
            refresher.calls.append(tokens)
            answer = answers.pop(0)
            if isinstance(answer, BaseException):
                client._set_status("connected", "3.3.5")
                client._set_status("reconnecting")  # the connection drops again: the next reconnect decides
                _noted(client, None)
                raise answer
            return answer

        refresher.refresh = refresh  # type: ignore[method-assign]
        fake_refresher(refresher)
        client, state = self._reconnected()

        assert await _client.query(client, "RETURN 1;") == 1

        assert len(refresher.calls) == 2
        assert state.checked == state.generation == 2
        assert _stored() == _A_NEW

    @pytest.mark.parametrize("where", ["during-the-exchange", "as-the-renewal-returns"])
    async def test_another_identity_stored_during_the_renewal_replaces_the_client(
        self, fake_refresher: Any, monkeypatch: pytest.MonkeyPatch, where: str
    ) -> None:
        if where == "as-the-renewal-returns":
            _renewal_storing_bob(monkeypatch)
        else:
            fake_refresher(_FakeRefresher(_sdk.Tokens(_A_NEW.access, _A_NEW.refresh), before_answer=_bob_stored_elsewhere))
        client, _ = self._reconnected()

        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client.query(client, "RETURN 1;")

        assert caught.value.retryable is True, "the connection's identity changed: the drop error, retryable"
        assert [first for method, first, _, _ in client.requests if method == "authenticate"] == [_A], (
            "Alice's renewed token is never put on the client"
        )
        assert "query" not in client.data_requests()
        assert _stored() == _B_PAIR
        assert _client.is_retired(client) and _cached() is None

    async def test_another_identity_stored_while_the_session_is_put_back_replaces_the_client(self) -> None:
        client, _ = _shared("stored", _A)
        client._set_status("reconnecting")
        _noted(client, None)
        client.during_authenticate.append(_bob_stored_elsewhere)

        with pytest.raises(SurrealDbConnectionError) as caught:
            await _client.query(client, "RETURN 1;")

        assert caught.value.retryable is True
        assert [first for method, first, _, _ in client.requests if method == "authenticate"] == [_A]
        assert "query" not in client.data_requests()
        assert _stored() == _B_PAIR
        assert _client.is_retired(client) and _cached() is None


class _NewClient:
    """A freshly opened client the stored session is replayed on: records the tokens it is given, refuses those in
    ``refused`` (as the server refuses an expired token) and fails the connection on those in ``unreachable``. Like
    the SDK's HTTP client, it carries a token before the server answers."""

    def __init__(self, *, refused: tuple[str, ...] = (_A,), unreachable: tuple[str, ...] = ()) -> None:
        self.token: str | None = None
        self.given: list[str] = []
        self.refused = refused
        self.unreachable = unreachable

    async def authenticate(self, token: str) -> None:
        self.given.append(token)
        self.token = token
        if token in self.unreachable:
            raise ConnectionResetError("the connection is gone")
        if token in self.refused:
            raise _sdk.ServerError("NotAllowed", "The token has expired")


@pytest.mark.usefixtures("no_session")
class TestReplayRenewalUnit:
    """§5.6 "After reconnect() or on another loop": a new client of a server URL renews a refused stored session with
    :meth:`_renew_on_client` and carries the renewed one; every other outcome takes back the token it put on it."""

    async def test_a_renewed_session_is_carried_by_the_new_client(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(_sdk.Tokens(_A_NEW.access, _A_NEW.refresh)))
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        client = _NewClient()

        await SurrealDBConnectionManager._replay_session(client, renew=True)

        assert [_pair(tokens) for tokens in refresher.calls] == [_pair(_A_PAIR)]
        assert client.given == [_A, _A_RENEWED] and client.token == _A_RENEWED
        assert _stored() == _A_NEW

    async def test_without_renew_the_refused_session_is_forgotten_without_an_exchange(self, fake_refresher: Any) -> None:
        refresher = fake_refresher(_FakeRefresher(AssertionError("no exchange")))
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        client = _NewClient()

        with pytest.raises(SurrealDbAuthenticationError, match="restoring the session"):
            await SurrealDBConnectionManager._replay_session(client)

        assert refresher.calls == [] and client.token is None
        assert _stored() is None

    async def test_another_identity_stored_as_the_renewal_returns_is_not_carried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        asked = _renewal_storing_bob(monkeypatch)
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        client = _NewClient()

        with pytest.raises(SurrealDbConnectionError) as caught:
            await SurrealDBConnectionManager._replay_session(client, renew=True)

        assert str(caught.value) == "The connection dropped while restoring the session."
        assert caught.value.retryable is True, "the next call replays the session stored then"
        assert asked == [_A_PAIR]
        assert client.given == [_A] and client.token is None, "Alice's renewed token is never put on the client"
        assert _stored() == _B_PAIR

    async def test_a_connection_failure_putting_the_renewed_token_keeps_the_renewed_session(self, fake_refresher: Any) -> None:
        fake_refresher(_FakeRefresher(_sdk.Tokens(_A_NEW.access, _A_NEW.refresh)))
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        client = _NewClient(unreachable=(_A_RENEWED,))

        with pytest.raises(SurrealDbConnectionError) as caught:
            await SurrealDBConnectionManager._replay_session(client, renew=True)

        assert caught.value.retryable is True
        assert client.given == [_A, _A_RENEWED] and client.token is None
        assert _stored() == _A_NEW

    async def test_a_refused_renewed_token_forgets_the_session_it_stored(self, fake_refresher: Any) -> None:
        fake_refresher(_FakeRefresher(_sdk.Tokens(_A_NEW.access, _A_NEW.refresh)))
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        events = _auth_events()
        client = _NewClient(refused=(_A, _A_RENEWED))

        with pytest.raises(SurrealDbAuthenticationError, match="restoring the session") as caught:
            await SurrealDBConnectionManager._replay_session(client, renew=True)

        assert isinstance(caught.value.__cause__, _sdk.ServerError)
        assert client.token is None
        assert _stored() is None
        assert events == [_A_NEW, None]

    async def test_a_refused_renewal_forgets_the_session_by_its_access_token(self, fake_refresher: Any) -> None:
        fake_refresher(_FakeRefresher(_sdk.ServerError("NotAllowed", "There was a problem with authentication")))
        SurrealDBConnectionManager._set_stored(_A_PAIR)
        events = _auth_events()
        client = _NewClient()

        with pytest.raises(SurrealDbAuthenticationError, match="restoring the session") as caught:
            await SurrealDBConnectionManager._replay_session(client, renew=True)

        assert isinstance(caught.value.__cause__, SurrealDbAuthenticationError)
        assert client.given == [_A] and client.token is None
        assert _stored() is None, "the refresh token was dropped first: forgotten by the refused access token"
        assert events == [AuthTokens(_A, None), None]


# ==================== HTTP 401: one replay (E2E) ====================


_R401_USER = "res_401_owner"
_R401_PASSWORD = "r401-passphrase"
_R401_TABLE = "res_401_row"
_R401_ACCESS = "res_401_acct"


def _replacements_spy(monkeypatch: pytest.MonkeyPatch, connection: Any) -> list[Any]:
    """The clients *connection* replaced after a 401, from now on."""
    replaced: list[Any] = []
    replace = connection._open_replacement

    async def counting(cls: Any, client: Any) -> Any:
        replaced.append(client)
        return await replace(client)

    monkeypatch.setattr(connection, "_open_replacement", classmethod(counting))
    return replaced


async def _redefine_user(root: Any) -> None:
    """The configured user removed and defined again with the same password: the tokens issued before are refused."""
    await _client.query(root, f"REMOVE USER IF EXISTS {_R401_USER} ON ROOT;")
    await _client.query(root, f"DEFINE USER {_R401_USER} ON ROOT PASSWORD '{_R401_PASSWORD}' ROLES OWNER;")


class TestHttp401E2E:
    """AC-9: over HTTP, the requests the server refuses with 401 for the configured identity run once, on one new
    client signed in afresh; a stored session without a refresh token is not replayed."""

    @contextlib.asynccontextmanager
    async def _configured_http(self) -> AsyncIterator[tuple[Any, Any]]:
        """A temporary root user configured on the HTTP connection ``r401``: the root client and that connection."""
        manager = SurrealDBConnectionManager
        async with orm_client(_R401_TABLE) as root:
            await _redefine_user(root)
            await _client.query(root, f"DEFINE TABLE {_R401_TABLE} SCHEMALESS PERMISSIONS FULL;")
            try:
                async with CuttableProxy() as proxy:
                    manager.add_connection(
                        "r401",
                        url=proxy.url("http"),
                        user=_R401_USER,
                        password=_R401_PASSWORD,
                        namespace="ns",
                        database="db",
                    )
                    try:
                        yield root, manager._manager_for("r401")
                    finally:
                        await manager.remove_connection("r401")
            finally:
                with contextlib.suppress(Exception):
                    await _client.query(root, f"REMOVE USER IF EXISTS {_R401_USER} ON ROOT;")

    async def test_a_burst_refused_for_the_configured_identity_runs_once_on_one_new_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = SurrealDBConnectionManager
        async with self._configured_http() as (root, connection):
            replaced = _replacements_spy(monkeypatch, connection)
            async with manager.using("r401"):
                old = await manager.get_client()
                assert await _client.query(old, "RETURN $token.ID;") == _R401_USER
                closes: list[int] = []
                close = old.close

                async def counting_close() -> None:
                    closes.append(1)
                    await close()

                monkeypatch.setattr(old, "close", counting_close)
                await _redefine_user(root)

                await asyncio.gather(*(_client.create(old, _sdk.RecordID(_R401_TABLE, f"r{i}"), {}) for i in range(10)))

                assert replaced == [old], "one new client for the whole burst"
                new = await manager.get_client()
                assert new is not old
                assert await _client.query(new, "RETURN $token.ID;") == _R401_USER
                async with asyncio.timeout(5):
                    while not closes:
                        await asyncio.sleep(0.02)
            rows = await _client.query(root, f"SELECT VALUE record::id(id) FROM {_R401_TABLE};")
            assert sorted(rows) == sorted(f"r{i}" for i in range(10)), "each request ran exactly once"

    async def test_a_buffered_transaction_refused_with_401_commits_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manager = SurrealDBConnectionManager
        async with self._configured_http() as (root, connection):
            replaced = _replacements_spy(monkeypatch, connection)
            async with manager.using("r401"):
                old = await manager.get_client()
                assert await _client.query(old, "RETURN 1;") == 1
                await _redefine_user(root)
                async with manager.transaction() as tx:
                    for i in range(3):
                        await tx.add(f"CREATE {_R401_TABLE}:t{i};")
                assert len(replaced) == 1
            rows = await _client.query(root, f"SELECT VALUE record::id(id) FROM {_R401_TABLE};")
            assert sorted(rows) == ["t0", "t1", "t2"]

    async def test_without_renew_access_a_refused_request_raises_and_does_not_run(self) -> None:
        manager = SurrealDBConnectionManager
        async with self._configured_http() as (root, connection):
            manager.add_connection(
                "r401_fixed",
                url=connection.get_url(),
                user=_R401_USER,
                password=_R401_PASSWORD,
                namespace="ns",
                database="db",
                renew_access=False,
            )
            try:
                async with manager.using("r401_fixed"):
                    old = await manager.get_client()
                    assert await _client.query(old, "RETURN 1;") == 1
                    await _redefine_user(root)
                    with pytest.raises(SurrealDbConnectionError) as caught:
                        await _client.create(old, _sdk.RecordID(_R401_TABLE, "fixed"), {})
                    assert caught.value.retryable is False and caught.value.may_have_run is False
                    assert await manager.get_client() is old
            finally:
                await manager.remove_connection("r401_fixed")
            assert await _client.query(root, f"SELECT VALUE record::id(id) FROM {_R401_TABLE};") == []

    @pytest.mark.usefixtures("no_session")
    async def test_a_stored_session_without_a_refresh_token_is_not_replayed(self) -> None:
        manager = SurrealDBConnectionManager
        try:
            async with _exchange_server("http") as (_proxy, client, _refreshable):
                head = f"DEFINE ACCESS {_R401_ACCESS} ON DATABASE TYPE RECORD {_EXCHANGE_SIGNUP}"
                await _client.query(client, f"REMOVE ACCESS IF EXISTS {_R401_ACCESS} ON DATABASE;")
                await _client.query(client, f"{head} DURATION FOR TOKEN 1h, FOR SESSION 1h;")
                tokens = await manager.signup(
                    access=_R401_ACCESS,
                    variables={"email": f"{uuid4().hex}@example.test", "pass": _EXCHANGE_PASSWORD},
                )
                assert tokens.refresh is None
                async with manager.ephemeral_client() as other:
                    await other.signin({"username": "root", "password": "root"})
                    await other.use("ns", "db")
                    # A new signing key: the tokens issued before are refused.
                    await _client.query(other, f"REMOVE ACCESS {_R401_ACCESS} ON DATABASE;")
                    await _client.query(other, f"{head} DURATION FOR TOKEN 1h, FOR SESSION 1h;")

                with pytest.raises(SurrealDbConnectionError) as caught:
                    await _client.create(client, _sdk.RecordID(_EXCHANGE_TABLE, "refused"), {})

                assert caught.value.retryable is False and caught.value.may_have_run is False
                assert manager.get_session_token() == tokens.access, "only the reconnect replay forgets a session"
                assert await manager.get_client() is client
        finally:
            async with orm_client(_EXCHANGE_TABLE) as root:
                with contextlib.suppress(Exception):
                    await _client.query(root, f"REMOVE ACCESS IF EXISTS {_R401_ACCESS} ON DATABASE;")
            await SurrealDBConnectionManager.unset_connection()


# ==================== Stored-session renewal on refusal (E2E, expiry) ====================


_RENEW_ACCESS = "res_renew_acct"


async def _short_refreshable_session(client: Any) -> AuthTokens:
    """A record user of an access method whose tokens last 1 s and come with a refresh token, signed up and stored;
    skips on a server without refresh tokens (SurrealDB 2.x)."""
    if not client.is_feature_supported(_sdk.Features.REFRESH_TOKENS):
        pytest.skip("refresh tokens need SurrealDB 3.x")
    await _client.query(client, f"REMOVE ACCESS IF EXISTS {_RENEW_ACCESS} ON DATABASE;")
    await _client.query(
        client,
        f"DEFINE ACCESS {_RENEW_ACCESS} ON DATABASE TYPE RECORD {_EXCHANGE_SIGNUP} "
        "WITH REFRESH DURATION FOR TOKEN 1s, FOR SESSION 1h, FOR GRANT 1h;",
    )
    tokens = await SurrealDBConnectionManager.signup(
        access=_RENEW_ACCESS, variables={"email": f"{uuid4().hex}@example.test", "pass": _EXCHANGE_PASSWORD}
    )
    assert tokens.refresh is not None
    return tokens


async def _drop_renew_access() -> None:
    async with orm_client(_EXCHANGE_TABLE, _LIVE_TABLE) as root:
        with contextlib.suppress(Exception):
            await _client.query(root, f"REMOVE ACCESS IF EXISTS {_RENEW_ACCESS} ON DATABASE;")
    await SurrealDBConnectionManager.unset_connection()


def _exchanges(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The refresh tokens the manager spends from now on, in order."""
    spent: list[str] = []
    refresh = _client.refresh

    async def counting(client: Any, access: str, refresh_token: str) -> Any:
        spent.append(refresh_token)
        return await refresh(client, access, refresh_token)

    monkeypatch.setattr(_client, "refresh", counting)
    return spent


@pytest.mark.usefixtures("no_session", "fast_streams")
class TestStoredRenewalExpiryE2E:
    """AC-7 (E4, E5, E6): a stored session whose access token expired is renewed once with its refresh token when the
    server refuses it, and the requests run as the same user; with ``renew_access=False`` it is forgotten."""

    async def test_e4_a_websocket_reconnect_renews_the_expired_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        try:
            async with _exchange_server("ws", reconnect=_FAST) as (proxy, client, _refreshable):
                await _define_live_table(client)
                first = await _short_refreshable_session(client)
                record, _access = await _client.query(client, _WHO)
                events = _auth_events()
                spent = _exchanges(monkeypatch)
                async with ResLiveRow.objects().live() as stream:
                    old = stream.live_id
                    await asyncio.sleep(4.0)  # a 1 s token: expired for 3 s at least
                    watch = _Watch(client)
                    before = await watch.cut(proxy)

                    answers = await asyncio.wait_for(asyncio.gather(*(_client.query(client, _WHO) for _ in range(3))), 15)

                    assert answers == [[record, _RENEW_ACCESS]] * 3
                    assert spent == [first.refresh], "the refresh token is spent once"
                    assert _requests_sent(proxy, "refresh") == 1
                    assert "refresh" not in proxy.log[0].methods() and "refresh" not in proxy.log[before].methods()
                    renewed = _stored()
                    assert renewed is not None and renewed.access != first.access and renewed.refresh != first.refresh
                    assert events == [renewed]
                    assert await SurrealDBConnectionManager.get_client() is client
                    await _moved(stream, old)
                    await ResLiveRow(id="after", n=1).save()
                    assert (await _next(stream)).record_id.split(":", 1)[-1] == "after"
        finally:
            await _drop_renew_access()

    async def test_e5_an_http_request_refused_with_401_runs_once_after_the_renewal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        try:
            async with _exchange_server("http") as (_proxy, client, _refreshable):
                first = await _short_refreshable_session(client)
                events = _auth_events()
                spent = _exchanges(monkeypatch)
                await asyncio.sleep(4.0)  # a 1 s token: expired for 3 s at least

                await _client.create(client, _sdk.RecordID(_EXCHANGE_TABLE, "e5"), {"n": 1})

                assert spent == [first.refresh]
                renewed = _stored()
                assert renewed is not None and renewed.access != first.access and renewed.refresh != first.refresh
                assert events == [renewed]
                assert await SurrealDBConnectionManager.get_client() is client
                rows = await _client.query(client, f"SELECT VALUE record::id(id) FROM {_EXCHANGE_TABLE} WHERE n = 1;")
                assert rows == ["e5"]
                # The token the ORM stored is the live one.
                again = await SurrealDBConnectionManager.signin(access=_RENEW_ACCESS, refresh=renewed.refresh, store=False)
                assert again.access
        finally:
            await _drop_renew_access()

    async def test_e6_without_renew_access_the_expired_session_is_forgotten(self, monkeypatch: pytest.MonkeyPatch) -> None:
        try:
            async with _exchange_server("ws", reconnect=_FAST, renew_access=False) as (proxy, client, _refreshable):
                first = await _short_refreshable_session(client)
                spent = _exchanges(monkeypatch)
                await asyncio.sleep(4.0)  # a 1 s token: expired for 3 s at least
                watch = _Watch(client)
                await watch.cut(proxy)

                outcomes = await asyncio.wait_for(
                    asyncio.gather(*(_client.query(client, _WHO) for _ in range(3)), return_exceptions=True), 15
                )

                assert all(isinstance(outcome, SurrealDbAuthenticationError) for outcome in outcomes), outcomes
                assert spent == [] and _requests_sent(proxy, "refresh") == 0
                assert SurrealDBConnectionManager.get_session_token() is None
                fresh = await SurrealDBConnectionManager.get_client()
                assert fresh is not client
                assert await _client.query(fresh, "RETURN [$auth.id, $token.ID];") == [None, "root"]
                assert first.refresh is not None
        finally:
            await _drop_renew_access()


async def _who_on_another_loop() -> Any:
    """``$auth.id`` and the access method of the default connection's client on a new event loop (a thread of its
    own): what a client opened there runs as, or the exception its opening raised."""

    async def main() -> Any:
        client = await SurrealDBConnectionManager.get_client()
        try:
            return await _client.query(client, _WHO)
        finally:
            await client.close()

    def run() -> Any:
        try:
            return asyncio.run(main())
        except BaseException as exc:  # handed to the test's assertion
            return exc

    return await asyncio.to_thread(run)


@pytest.mark.usefixtures("no_session", "fast_streams")
class TestStoredRenewalOnNewClientE2E:
    """§5.6 "After reconnect() or on another loop": every new client of a server URL (``reconnect()``, the client after
    a ``reconnect=False`` drop, another event loop's first client) puts the stored session back; when the server
    refuses its expired access token, the ORM renews it once with the stored refresh token (``renew_access``) and the
    client runs as the same user. Without a renewal, the session is forgotten, as in v0.50.0."""

    @pytest.mark.parametrize("scheme", ["ws", "http"])
    async def test_reconnect_renews_the_expired_session(self, monkeypatch: pytest.MonkeyPatch, scheme: str) -> None:
        try:
            async with _exchange_server(scheme) as (_proxy, client, _refreshable):
                first = await _short_refreshable_session(client)
                record, _access = await _client.query(client, _WHO)
                events = _auth_events()
                spent = _exchanges(monkeypatch)
                await asyncio.sleep(4.0)  # a 1 s token: expired for 3 s at least

                fresh = await SurrealDBConnectionManager.reconnect()

                renewed = _stored()
                # Read before any request: a 1 s token may expire again (an HTTP request would then renew it).
                assert spent == [first.refresh], "the refresh token is spent exactly once"
                assert events == [renewed]
                assert renewed is not None and renewed.access != first.access and renewed.refresh != first.refresh
                assert SurrealDBConnectionManager.get_session_token() == renewed.access
                assert SurrealDBConnectionManager.get_refresh_token() == renewed.refresh
                assert fresh is not client
                assert await SurrealDBConnectionManager.get_client() is fresh
                assert await _client.query(fresh, _WHO) == [record, _RENEW_ACCESS]
        finally:
            await _drop_renew_access()

    async def test_a_client_after_a_drop_without_reconnect_renews_the_expired_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        try:
            async with _exchange_server("ws", reconnect=False) as (proxy, client, _refreshable):
                first = await _short_refreshable_session(client)
                record, _access = await _client.query(client, _WHO)
                events = _auth_events()
                spent = _exchanges(monkeypatch)
                await asyncio.sleep(4.0)  # a 1 s token: expired for 3 s at least
                await _Watch(client).cut(proxy, until="disconnected")

                fresh = await SurrealDBConnectionManager.get_client()

                renewed = _stored()
                assert spent == [first.refresh]
                assert events == [renewed]
                assert renewed is not None and renewed.access != first.access and renewed.refresh != first.refresh
                assert fresh is not client
                assert await _client.query(fresh, _WHO) == [record, _RENEW_ACCESS]
        finally:
            await _drop_renew_access()

    async def test_another_event_loops_first_client_renews_the_expired_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        try:
            async with _exchange_server("ws") as (_proxy, client, _refreshable):
                first = await _short_refreshable_session(client)
                record, _access = await _client.query(client, _WHO)
                events = _auth_events()
                spent = _exchanges(monkeypatch)
                await asyncio.sleep(4.0)  # a 1 s token: expired for 3 s at least

                other = await _who_on_another_loop()

                assert other == [record, _RENEW_ACCESS]
                renewed = _stored()
                assert spent == [first.refresh]
                assert events == [renewed]
                assert renewed is not None and renewed.access != first.access and renewed.refresh != first.refresh
        finally:
            await _drop_renew_access()

    async def test_two_loops_replaying_at_once_spend_the_refresh_token_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        try:
            async with _exchange_server("ws") as (_proxy, client, _refreshable):
                first = await _short_refreshable_session(client)
                record, _access = await _client.query(client, _WHO)
                events = _auth_events()
                spent = _exchanges(monkeypatch)
                await asyncio.sleep(4.0)  # a 1 s token: expired for 3 s at least

                fresh, other = await asyncio.gather(SurrealDBConnectionManager.reconnect(), _who_on_another_loop())

                assert other == [record, _RENEW_ACCESS]
                assert await _client.query(fresh, _WHO) == [record, _RENEW_ACCESS]
                renewed = _stored()
                assert spent == [first.refresh], "single-flight across event loops"
                assert events == [renewed]
                assert renewed is not None and renewed.refresh != first.refresh
        finally:
            await _drop_renew_access()

    async def test_without_renew_access_reconnect_forgets_the_expired_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        try:
            async with _exchange_server("ws", renew_access=False) as (_proxy, client, _refreshable):
                first = await _short_refreshable_session(client)
                events = _auth_events()
                spent = _exchanges(monkeypatch)
                await asyncio.sleep(4.0)  # a 1 s token: expired for 3 s at least

                with pytest.raises(SurrealDbAuthenticationError, match="restoring the session"):
                    await SurrealDBConnectionManager.reconnect()

                assert spent == []
                assert events == [None]
                assert _stored() is None
                fresh = await SurrealDBConnectionManager.get_client()
                assert fresh is not client
                assert await _client.query(fresh, "RETURN [$auth.id, $token.ID];") == [None, "root"]
                assert first.refresh is not None
        finally:
            await _drop_renew_access()

    @pytest.mark.parametrize("how", ["revoked", "refused"])
    async def test_a_refresh_token_that_cannot_renew_forgets_the_expired_session(
        self, monkeypatch: pytest.MonkeyPatch, how: str
    ) -> None:
        try:
            async with _exchange_server("ws") as (_proxy, client, _refreshable):
                first = await _short_refreshable_session(client)
                assert first.refresh is not None
                if how == "revoked":
                    await SurrealDBConnectionManager.revoke_tokens()
                else:
                    # Spent elsewhere: the server refuses the stored refresh token from then on.
                    async with SurrealDBConnectionManager.ephemeral_client() as elsewhere:
                        await _client.refresh(elsewhere, first.access, first.refresh)
                events = _auth_events()
                await asyncio.sleep(4.0)  # a 1 s token: expired for 3 s at least

                with pytest.raises(SurrealDbAuthenticationError, match="restoring the session"):
                    await SurrealDBConnectionManager.reconnect()

                assert _stored() is None
                if how == "refused":
                    assert events == [AuthTokens(first.access, None), None], "the refused refresh token goes first"
                else:
                    assert events == [None]
                fresh = await SurrealDBConnectionManager.get_client()
                assert fresh is not client
                assert await _client.query(fresh, "RETURN [$auth.id, $token.ID];") == [None, "root"]
        finally:
            await _drop_renew_access()

    async def test_a_connection_failure_during_the_renewal_keeps_the_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        try:
            async with _exchange_server("ws") as (_proxy, client, _refreshable):
                first = await _short_refreshable_session(client)
                record, _access = await _client.query(client, _WHO)
                events = _auth_events()
                refresh = _client.refresh
                failing = [True]

                async def unreachable(target: Any, access: str, refresh_token: str) -> Any:
                    if failing[0]:
                        error = SurrealDbConnectionError("Can't reach the database.")
                        error.retryable = True
                        raise error
                    return await refresh(target, access, refresh_token)

                monkeypatch.setattr(_client, "refresh", unreachable)
                await asyncio.sleep(4.0)  # a 1 s token: expired for 3 s at least

                with pytest.raises(SurrealDbConnectionError) as caught:
                    await SurrealDBConnectionManager.reconnect()

                assert str(caught.value) == "The connection dropped while restoring the session."
                assert caught.value.retryable is True
                assert _stored() == first, "the session is kept"
                assert events == []
                assert await SurrealDBConnectionManager.get_client() is client, "nothing changed"

                failing[0] = False
                fresh = await SurrealDBConnectionManager.reconnect()

                renewed = _stored()
                assert events == [renewed]
                assert renewed is not None and renewed.refresh != first.refresh
                assert await _client.query(fresh, _WHO) == [record, _RENEW_ACCESS]
        finally:
            await _drop_renew_access()


# ==================== Live queries next to an HTTP default connection (E2E) ====================


_COMPANION_TABLE = "ResCompanion"


class ResCompanion(BaseSurrealModel):
    model_config = surreal_orm_lite.SurrealConfigDict(table_name=_COMPANION_TABLE, connection="res_live")

    id: str
    n: int = 0


@pytest.mark.usefixtures("no_session", "fast_streams")
class TestHttpDefaultLiveCompanionE2E:
    """AC-16 (#335): with an HTTP default connection, the models streamed live ride a WebSocket connection of their
    own, which survives a drop while the default connection keeps writing over HTTP."""

    @pytest.mark.parametrize("routing", ["model", "using"])
    async def test_a_live_stream_on_a_websocket_companion_survives_a_cut(self, routing: str) -> None:
        manager = SurrealDBConnectionManager
        async with orm_client(_COMPANION_TABLE) as root:
            await _client.query(root, f"DEFINE TABLE {_COMPANION_TABLE} SCHEMALESS PERMISSIONS FULL;")
            http_url = _ws_url().replace("ws://", "http://").removesuffix("/rpc")
            try:
                async with CuttableProxy() as proxy:
                    manager.set_connection(http_url, "root", "root", "ns", "db")
                    manager.add_connection(
                        "res_live",
                        url=proxy.url("ws"),
                        user="root",
                        password="root",
                        namespace="ns",
                        database="db",
                        reconnect=_FAST,
                    )
                    live_client = await manager.get_client("res_live")
                    watch = _Watch(live_client)
                    context = manager.using("res_live") if routing == "using" else contextlib.nullcontext()
                    async with context, ResCompanion.objects().live() as stream:  # type: ignore[attr-defined]
                        old = stream.live_id
                        await watch.cut(proxy)
                        default = await manager.get_client()
                        # The default connection keeps writing over HTTP during the outage.
                        await _client.create(default, _sdk.RecordID(_COMPANION_TABLE, "during"), {"n": 1})
                        await _moved(stream, old)
                        await _client.create(default, _sdk.RecordID(_COMPANION_TABLE, "after"), {"n": 2})
                        seen: list[str] = []
                        while "after" not in seen:
                            seen.append((await _next(stream)).record_id.split(":", 1)[-1])
                        assert await manager.get_client("res_live") is live_client
                        assert manager.get_status() == "connected"
                    async with manager.using("res_live"):
                        assert manager.get_status() == "connected"
                    rows = await _client.query(default, f"SELECT VALUE record::id(id) FROM {_COMPANION_TABLE};")
                    assert sorted(rows) == ["after", "during"]
            finally:
                with contextlib.suppress(ValueError):
                    await manager.remove_connection("res_live")
                manager.set_connection(_ws_url(), "root", "root", "ns", "db")  # for the table's removal
