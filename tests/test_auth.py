"""Tests for v0.16.0 connection-level authentication.

The pure helpers (token container, payload building, error normalisation) are unit-tested;
everything that talks to a server lives in a ``…E2E`` class and runs on both DB lines.

Two facts, measured on :8001 (3.2.4) and :8002 (2.6.5), shape these tests:

- The SDK raises a *different* exception type per DB line for the same failure (a wrong
  password is ``NotFoundError`` on 3.x and ``InternalError`` on 2.6.x), so every assertion is
  on the ORM's exception **type**, never on the server's wording.
- A duplicate signin identifier makes 2.6.x fail while 3.x picks a record, so every E2E row
  uses a ``uuid4``-derived identifier and the suite stays order-independent (issue #160).
"""

import contextlib
import os
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel as PydanticBaseModel

from surreal_orm_lite import SurrealDBConnectionManager, _client
from surreal_orm_lite.auth import AuthTokens, build_auth_payload, wrap_auth_error
from surreal_orm_lite.exceptions import (
    SurrealDbAuthenticationError,
    SurrealDbError,
    SurrealDbValidationError,
)


class TestAuthTokens:
    def test_carries_the_access_and_refresh_tokens(self) -> None:
        tokens = AuthTokens("jwt-value", "surreal-refresh-value")
        assert tokens.access == "jwt-value"
        assert tokens.refresh == "surreal-refresh-value"

    def test_refresh_defaults_to_none(self) -> None:
        """2.6.x never issues one, and a 3.x access method without WITH REFRESH does not either."""
        assert AuthTokens("jwt-value").refresh is None

    def test_is_frozen(self) -> None:
        tokens = AuthTokens("jwt-value")
        with pytest.raises(Exception):  # noqa: B017 — FrozenInstanceError is not public API
            tokens.access = "other"  # type: ignore[misc]

    def test_repr_redacts_both_tokens(self) -> None:
        """A repr reaches logs, tracebacks and pytest assertion diffs — a JWT must not."""
        tokens = AuthTokens("jwt-value", "surreal-refresh-value")
        rendered = repr(tokens)
        assert "jwt-value" not in rendered
        assert "surreal-refresh-value" not in rendered
        assert "redacted" in rendered

    def test_repr_still_says_whether_a_refresh_token_is_present(self) -> None:
        """Redaction must not cost the one bit of information the repr is read for."""
        assert repr(AuthTokens("jwt-value")) != repr(AuthTokens("jwt-value", "surreal-refresh-value"))

    def test_str_does_not_hand_back_the_jwt(self) -> None:
        """No ``__str__`` shortcut: an f-string must never interpolate a token by accident."""
        tokens = AuthTokens("jwt-value")
        assert str(tokens) != "jwt-value"
        assert "jwt-value" not in f"{tokens}"


class TestBuildAuthPayloadRecordAccess:
    def test_fills_namespace_and_database_from_the_configured_connection(self) -> None:
        assert build_auth_payload(
            access="acct",
            variables={"email": "a@b.c"},
            default_namespace="ns",
            default_database="db",
        ) == {
            "namespace": "ns",
            "database": "db",
            "access": "acct",
            "variables": {"email": "a@b.c"},
        }

    def test_explicit_namespace_and_database_win(self) -> None:
        payload = build_auth_payload(
            access="acct",
            variables={"email": "a@b.c"},
            namespace="other_ns",
            database="other_db",
            default_namespace="ns",
            default_database="db",
        )
        assert payload["namespace"] == "other_ns"
        assert payload["database"] == "other_db"

    def test_requires_a_namespace_and_database_from_somewhere(self) -> None:
        """The server rejects a record signin without them, so fail before the round trip."""
        with pytest.raises(ValueError):
            build_auth_payload(access="acct", variables={"email": "a@b.c"})


class TestBuildAuthPayloadSystemUser:
    def test_does_not_inject_the_configured_namespace_or_database(self) -> None:
        """A root user is defined at neither level. Injecting ns/db would turn a root signin
        into a database-user signin, which fails against a server that has no such user."""
        assert build_auth_payload(
            username="root",
            password="root",
            default_namespace="ns",
            default_database="db",
        ) == {"username": "root", "password": "root"}

    def test_a_namespace_user_passes_its_namespace_explicitly(self) -> None:
        assert build_auth_payload(
            username="ns_user",
            password="pw",
            namespace="ns",
            default_namespace="ignored",
        ) == {"username": "ns_user", "password": "pw", "namespace": "ns"}

    def test_a_database_user_passes_both_levels_explicitly(self) -> None:
        assert build_auth_payload(
            username="db_user",
            password="pw",
            namespace="ns",
            database="db",
        ) == {"username": "db_user", "password": "pw", "namespace": "ns", "database": "db"}


class TestBuildAuthPayloadRefreshExchange:
    def test_puts_the_refresh_token_at_the_top_level(self) -> None:
        """Measured on 3.2.4: nesting it under ``variables`` fails with NotAllowedError."""
        assert build_auth_payload(
            access="acct",
            refresh="surreal-refresh-x",
            default_namespace="ns",
            default_database="db",
        ) == {
            "namespace": "ns",
            "database": "db",
            "access": "acct",
            "refresh": "surreal-refresh-x",
        }


class TestBuildAuthPayloadValidation:
    def test_rejects_no_credentials_at_all(self) -> None:
        with pytest.raises(ValueError):
            build_auth_payload(default_namespace="ns", default_database="db")

    def test_rejects_mixing_a_system_user_with_record_access(self) -> None:
        with pytest.raises(ValueError):
            build_auth_payload(
                username="root",
                password="root",
                access="acct",
                variables={"email": "a@b.c"},
                default_namespace="ns",
                default_database="db",
            )

    def test_rejects_an_access_method_with_neither_variables_nor_refresh(self) -> None:
        with pytest.raises(ValueError):
            build_auth_payload(access="acct", default_namespace="ns", default_database="db")

    def test_rejects_variables_together_with_refresh(self) -> None:
        """One proves an identity from scratch, the other renews it — never both."""
        with pytest.raises(ValueError):
            build_auth_payload(
                access="acct",
                variables={"email": "a@b.c"},
                refresh="surreal-refresh-x",
                default_namespace="ns",
                default_database="db",
            )

    def test_rejects_a_refresh_token_without_an_access_method(self) -> None:
        with pytest.raises(ValueError):
            build_auth_payload(refresh="surreal-refresh-x", default_namespace="ns", default_database="db")

    def test_rejects_variables_without_an_access_method(self) -> None:
        with pytest.raises(ValueError):
            build_auth_payload(variables={"email": "a@b.c"}, default_namespace="ns", default_database="db")

    @pytest.mark.parametrize(
        ("username", "password"),
        [("root", None), (None, "root")],
    )
    def test_rejects_half_a_system_user(self, username: str | None, password: str | None) -> None:
        with pytest.raises(ValueError):
            build_auth_payload(username=username, password=password)

    def test_rejects_half_an_explicit_target_for_record_access(self) -> None:
        """An explicit namespace paired with the configured database points the signin at a
        target the caller never named. Explicit means explicit."""
        for half in ({"namespace": "other_ns"}, {"database": "other_db"}):
            with pytest.raises(ValueError):
                build_auth_payload(
                    access="acct",
                    variables={"email": "a@b.c"},
                    default_namespace="ns",
                    default_database="db",
                    **half,
                )

    def test_rejects_a_database_without_a_namespace(self) -> None:
        """SurrealDB scopes a database inside a namespace; the pair is meaningless alone."""
        with pytest.raises(ValueError):
            build_auth_payload(username="db_user", password="pw", database="db")


class TestWrapAuthError:
    @pytest.mark.parametrize(
        "raised",
        [
            ValueError("Invalid schema for Cbor WS encoding for authenticate"),
            RuntimeError("There was a problem with the database: No record was returned"),
            SurrealDbError("already an ORM error"),
        ],
    )
    def test_every_failure_becomes_one_authentication_error(self, raised: Exception) -> None:
        """These calls do nothing but authenticate, so any failure is an auth failure. Matching
        on wording was rejected: the same wrong password is ``NotFoundError`` on 3.x and
        ``InternalError`` on 2.6.x, and a malformed token never reaches the server at all."""
        assert isinstance(wrap_auth_error(raised, "signin"), SurrealDbAuthenticationError)

    def test_names_the_operation_that_failed(self) -> None:
        assert "signup" in str(wrap_auth_error(RuntimeError("boom"), "signup"))

    def test_keeps_the_original_message(self) -> None:
        assert "boom" in str(wrap_auth_error(RuntimeError("boom"), "signin"))

    def test_is_caught_by_existing_surreal_db_error_handlers(self) -> None:
        with pytest.raises(SurrealDbError):
            raise wrap_auth_error(RuntimeError("boom"), "signin")


# ---------------------------------------------------------------------------
# E2E — everything below talks to a real server and runs on both DB lines.
# ---------------------------------------------------------------------------


def _url(scheme: str = "ws") -> str:
    host = os.environ.get("SURREALDB_HOST", "localhost")
    port = os.environ.get("SURREALDB_PORT", "8000")
    return f"ws://{host}:{port}/rpc" if scheme == "ws" else f"http://{host}:{port}"


def _connect(scheme: str = "ws", *, renew_access: bool = True) -> None:
    SurrealDBConnectionManager.set_connection(
        url=_url(scheme), user="root", password="root", namespace="ns", database="db", renew_access=renew_access
    )


def _unique_email() -> str:
    """A fresh identifier per test row.

    Two records sharing the signin identifier make SurrealDB 2.6.x fail the signin outright
    ("No record was returned") while 3.x picks one — so a reused address would turn this suite
    order-dependent on one DB line only. Measured, not hypothetical.
    """
    return f"{uuid4().hex}@example.test"


AUTH_TABLE = "auth_user"
AUTH_ACCESS = "auth_acct"
PASSWORD = "s3cret-passphrase"

#: The record table grants the record user SELECT on itself. Without that permission `info()`
#: silently returns None on both DB lines — the single sharpest gotcha of this feature, and
#: the reason one test below asserts that None on purpose.
SELF_READABLE = "FOR select, update WHERE id = $auth.id"

DEFINE_ACCESS = f"""
DEFINE ACCESS OVERWRITE {AUTH_ACCESS} ON DATABASE TYPE RECORD
  SIGNUP ( CREATE {AUTH_TABLE} SET email = $email, pass = crypto::argon2::generate($pass) )
  SIGNIN ( SELECT * FROM {AUTH_TABLE} WHERE email = $email AND crypto::argon2::compare(pass, $pass) )
  DURATION FOR TOKEN 15m, FOR SESSION 12h;
"""


@contextlib.asynccontextmanager
async def auth_client(*, permissions: str = SELF_READABLE, scheme: str = "ws", renew_access: bool = True) -> AsyncIterator[Any]:
    """Connected ORM client with a record-access method defined, removed again afterwards.

    *renew_access* is the connection's renewal setting (v0.51.0); a test that pins the v0.50.x behaviour passes
    ``False``.

    An async context manager rather than a pytest fixture: the SDK's WebSocket client is bound
    to the event loop that created it, and fixtures run in the module-scoped loop while tests
    get their own — so the client must be opened inside the test's loop.

    The teardown re-signs in as root *before* cleaning up, because a test leaves the shared
    session authenticated as a record user (or anonymous), and neither can drop a table. It
    then calls ``unset_connection()`` so no session token survives into the next test.
    """
    _connect(scheme, renew_access=renew_access)
    client = await SurrealDBConnectionManager.get_client()
    await client.query(f"DEFINE TABLE OVERWRITE {AUTH_TABLE} SCHEMALESS PERMISSIONS {permissions};", {})
    await client.query(DEFINE_ACCESS, {})
    try:
        yield client
    finally:
        with contextlib.suppress(Exception):
            await client.signin({"username": "root", "password": "root"})
            await client.use("ns", "db")
        for statement in (
            f"REMOVE ACCESS {AUTH_ACCESS} ON DATABASE;",
            f"REMOVE ACCESS {REFRESH_ACCESS} ON DATABASE;",
            f"REMOVE TABLE {AUTH_TABLE};",
        ):
            with contextlib.suppress(Exception):
                await client.query(statement, {})
        await SurrealDBConnectionManager.unset_connection()


def _server_version(reported: str) -> tuple[int, int]:
    """``"surrealdb-3.3.0"`` → ``(3, 3)``: the major and minor the server reports."""
    major, minor = reported.rsplit("-", 1)[-1].split(".")[:2]
    return int(major), int(minor)


async def _signup(email: str) -> AuthTokens:
    return await SurrealDBConnectionManager.signup(access=AUTH_ACCESS, variables={"email": email, "pass": PASSWORD})


class TestSignupE2E:
    @pytest.mark.asyncio
    async def test_creates_the_record_and_returns_an_access_token(self) -> None:
        async with auth_client() as client:
            email = _unique_email()
            tokens = await _signup(email)

            assert isinstance(tokens, AuthTokens)
            assert tokens.access, "the server must issue an access token"
            assert await _client.query(client, "RETURN $auth;", {}) is not None

    @pytest.mark.asyncio
    async def test_a_plain_access_method_issues_no_refresh_token(self) -> None:
        """Only `DEFINE ACCESS … WITH REFRESH` yields one, and only on 3.x."""
        async with auth_client():
            assert (await _signup(_unique_email())).refresh is None


class TestSigninE2E:
    @pytest.mark.asyncio
    async def test_authenticates_an_existing_record_user(self) -> None:
        async with auth_client() as client:
            email = _unique_email()
            await _signup(email)
            # Drop back to root so the signin below is what actually proves the identity.
            await SurrealDBConnectionManager.signin(username="root", password="root")

            tokens = await SurrealDBConnectionManager.signin(access=AUTH_ACCESS, variables={"email": email, "pass": PASSWORD})

            assert tokens.access
            assert await _client.query(client, "RETURN $auth.email;", {}) == email

    @pytest.mark.asyncio
    async def test_authenticates_a_system_user(self) -> None:
        """Proven by regained privilege, not by ``$auth``.

        See the test below: a system-user signin restores root's permissions but leaves the
        record identity sitting in the session, so ``$auth`` is the wrong thing to assert on.
        """
        async with auth_client() as client:
            await _signup(_unique_email())  # leaves the session as a record user
            with pytest.raises(Exception):  # noqa: B017 — per-line type, asserted below
                await client.query("DEFINE TABLE OVERWRITE root_only SCHEMALESS;", {})

            tokens = await SurrealDBConnectionManager.signin(username="root", password="root")

            assert tokens.access
            await client.query("DEFINE TABLE OVERWRITE root_only SCHEMALESS;", {})
            await client.query("REMOVE TABLE root_only;", {})

    @pytest.mark.asyncio
    async def test_a_system_user_signin_and_the_record_identity(self) -> None:
        """Pins a server behaviour that changed in SurrealDB 3.3.0.

        Up to 3.2.x — and on the whole 2.x line, measured on 2.6.5 and 2.7.0 — signing in as
        root swaps the *permissions* but leaves ``$auth``, ``$access`` and ``$session.rd``
        pointing at the record user, so ``info()`` keeps reporting it. From 3.3.0 the system
        signin replaces the identity outright: all three are cleared and ``info()`` returns
        ``None``. Either way only ``invalidate()`` is a portable "log out", which is why the ORM
        documents it as such.

        Keyed on the server's own version rather than on a capability probe because this test
        exists to pin a server fact: if a future release moves it again, it must go red.
        """
        async with auth_client() as client:
            email = _unique_email()
            await _signup(email)
            server = await client.version()

            await SurrealDBConnectionManager.signin(username="root", password="root")

            identity = await _client.query(client, "RETURN [$auth.email, $access, $session.rd];", {})
            reported = await SurrealDBConnectionManager.info()
            if _server_version(server) >= (3, 3):
                assert identity == [None, None, None]
                assert reported is None
            else:
                assert identity[0] == email
                assert identity[1] == AUTH_ACCESS
                assert identity[2] is not None
                assert reported is not None and reported["email"] == email

    @pytest.mark.asyncio
    async def test_a_wrong_password_raises_an_authentication_error(self) -> None:
        """Asserted on type only: 3.x raises NotFoundError here and 2.6.x InternalError."""
        async with auth_client():
            email = _unique_email()
            await _signup(email)

            with pytest.raises(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.signin(
                    access=AUTH_ACCESS, variables={"email": email, "pass": "wrong-passphrase"}
                )

    @pytest.mark.asyncio
    async def test_an_unknown_access_method_raises_an_authentication_error(self) -> None:
        async with auth_client():
            with pytest.raises(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.signin(
                    access="no_such_access", variables={"email": _unique_email(), "pass": PASSWORD}
                )

    @pytest.mark.asyncio
    async def test_the_failure_is_caught_by_existing_surreal_db_error_handlers(self) -> None:
        async with auth_client():
            with pytest.raises(SurrealDbError):
                await SurrealDBConnectionManager.signin(
                    access="no_such_access", variables={"email": _unique_email(), "pass": PASSWORD}
                )


class TestAuthArgumentsAreValidatedBeforeAnyRequest:
    """Validation lives in ``build_auth_payload``, ahead of ``get_client()``.

    The spy makes that observable: a bad call must not even reach for a connection, so a
    typo never costs a round trip nor half-changes a live session.
    """

    @pytest.fixture
    def no_client_allowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _forbidden() -> Any:
            raise AssertionError("get_client() must not be reached for an invalid call")

        monkeypatch.setattr(SurrealDBConnectionManager, "get_client", _forbidden)

    @pytest.mark.asyncio
    async def test_signup_without_variables(self, no_client_allowed: None) -> None:
        with pytest.raises(ValueError):
            await SurrealDBConnectionManager.signup(access=AUTH_ACCESS)

    @pytest.mark.asyncio
    async def test_signup_without_an_access_method(self, no_client_allowed: None) -> None:
        with pytest.raises(ValueError):
            await SurrealDBConnectionManager.signup(variables={"email": "a@b.c"})

    @pytest.mark.asyncio
    async def test_signin_with_no_credentials_at_all(self, no_client_allowed: None) -> None:
        with pytest.raises(ValueError):
            await SurrealDBConnectionManager.signin()

    @pytest.mark.asyncio
    async def test_signin_mixing_a_system_user_with_record_access(self, no_client_allowed: None) -> None:
        with pytest.raises(ValueError):
            await SurrealDBConnectionManager.signin(
                username="root", password="root", access=AUTH_ACCESS, variables={"email": "a@b.c"}
            )


class AuthUser(PydanticBaseModel):
    """What a caller actually wants back from ``info()`` — extras (id, hash) are ignored."""

    email: str


class MismatchedUser(PydanticBaseModel):
    email: str
    subscription_tier: int  # no such field on the record


class TestInfoE2E:
    @pytest.mark.asyncio
    async def test_reports_the_authenticated_record(self) -> None:
        async with auth_client():
            email = _unique_email()
            await _signup(email)

            info = await SurrealDBConnectionManager.info()

            assert info is not None
            assert info["email"] == email

    @pytest.mark.asyncio
    async def test_hydrates_a_model_when_given_a_return_type(self) -> None:
        async with auth_client():
            email = _unique_email()
            await _signup(email)

            me = await SurrealDBConnectionManager.info(return_type=AuthUser)

            assert isinstance(me, AuthUser)
            assert me.email == email

    @pytest.mark.asyncio
    async def test_a_payload_that_does_not_fit_raises_a_validation_error(self) -> None:
        async with auth_client():
            await _signup(_unique_email())

            with pytest.raises(SurrealDbValidationError):
                await SurrealDBConnectionManager.info(return_type=MismatchedUser)

    @pytest.mark.asyncio
    async def test_returns_none_when_the_table_denies_the_record_user(self) -> None:
        """The quietest trap in this feature: the signin succeeded, the identity is real
        (``$auth`` is set), but the record cannot read *itself*, so the server hands back
        nothing. Same on both DB lines."""
        async with auth_client(permissions="NONE") as client:
            email = _unique_email()
            await _signup(email)
            assert await _client.query(client, "RETURN $auth;", {}) is not None, "the identity is real"

            assert await SurrealDBConnectionManager.info() is None

    @pytest.mark.asyncio
    async def test_a_return_type_does_not_turn_that_none_into_a_validation_error(self) -> None:
        """Coercing ``None`` would raise and point at the model — the wrong culprit entirely,
        since the cause is a table permission. ``None`` passes through untouched."""
        async with auth_client(permissions="NONE"):
            await _signup(_unique_email())

            assert await SurrealDBConnectionManager.info(return_type=AuthUser) is None

    @pytest.mark.asyncio
    async def test_returns_none_for_a_system_user(self) -> None:
        """On a *fresh* connection: root has never been a record here.

        Deliberately not written as "sign in as a record, then switch back to root": up to
        SurrealDB 3.2.x that leaves ``$auth`` pointing at the record and ``info()`` still
        reports it (see ``test_a_system_user_signin_and_the_record_identity``).
        """
        async with auth_client():
            assert await SurrealDBConnectionManager.info() is None

    @pytest.mark.asyncio
    async def test_an_anonymous_session_raises_an_authentication_error(self) -> None:
        async with auth_client() as client:
            await _signup(_unique_email())
            await client.invalidate()

            with pytest.raises(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.info()


class TestAuthenticateE2E:
    @pytest.mark.asyncio
    async def test_re_attaches_a_stored_token(self) -> None:
        """The web-app round trip: hand the JWT to a client, get it back on the next request."""
        async with auth_client():
            email = _unique_email()
            tokens = await _signup(email)
            await SurrealDBConnectionManager.invalidate()
            assert await SurrealDBConnectionManager.info() is None

            await SurrealDBConnectionManager.authenticate(tokens.access)

            info = await SurrealDBConnectionManager.info()
            assert info is not None and info["email"] == email

    @pytest.mark.asyncio
    async def test_a_malformed_token_raises_an_authentication_error(self) -> None:
        """The SDK rejects the shape client-side with a bare ``ValueError``; the ORM must not
        leak that — a caller catching ``SurrealDbAuthenticationError`` has to see this one."""
        async with auth_client():
            with pytest.raises(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.authenticate("not-a-jwt")

    @pytest.mark.asyncio
    async def test_a_failed_authenticate_leaves_the_stored_token_untouched(self) -> None:
        """The call failed, so it changed nothing. Only the ``get_client()`` replay drops a
        token, and only once the server has rejected the one it was holding."""
        async with auth_client():
            await _signup(_unique_email())
            before = SurrealDBConnectionManager.get_session_token()

            with pytest.raises(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.authenticate("not-a-jwt")

            assert SurrealDBConnectionManager.get_session_token() == before

    @pytest.mark.asyncio
    async def test_store_false_authenticates_without_adopting_the_identity(self) -> None:
        async with auth_client():
            tokens = await _signup(_unique_email())
            await SurrealDBConnectionManager.invalidate()

            await SurrealDBConnectionManager.authenticate(tokens.access, store=False)

            assert await SurrealDBConnectionManager.info() is not None, "the session did change"
            assert SurrealDBConnectionManager.get_session_token() is None, "but nothing was adopted"


class TestInvalidateE2E:
    @pytest.mark.asyncio
    async def test_leaves_the_connection_usable_at_the_configured_identity(self) -> None:
        """The SDK's ``invalidate()`` alone leaves the session anonymous, and every later ORM
        call on that shared client would fail. The ORM comes back at the configured identity, so "log out" does
        not mean "break the connection": v0.51.0 gives this event loop a new client for it."""
        async with auth_client():
            await _signup(_unique_email())

            await SurrealDBConnectionManager.invalidate()

            client = await SurrealDBConnectionManager.get_client()
            await client.query(f"SELECT * FROM {AUTH_TABLE};", {})  # no reconnect() needed

    @pytest.mark.asyncio
    async def test_really_ends_the_record_session(self) -> None:
        """Unlike a system-user signin, which leaves ``$auth`` in place."""
        async with auth_client():
            await _signup(_unique_email())

            await SurrealDBConnectionManager.invalidate()

            client = await SurrealDBConnectionManager.get_client()
            assert await _client.query(client, "RETURN $auth;", {}) is None

    @pytest.mark.asyncio
    async def test_forgets_the_session_token(self) -> None:
        async with auth_client():
            await _signup(_unique_email())
            assert SurrealDBConnectionManager.get_session_token() is not None

            await SurrealDBConnectionManager.invalidate()

            assert SurrealDBConnectionManager.get_session_token() is None
            assert SurrealDBConnectionManager.get_refresh_token() is None


class TestSessionIntrospectionE2E:
    @pytest.mark.asyncio
    async def test_tracks_signin_authenticate_and_invalidate(self) -> None:
        async with auth_client():
            assert not SurrealDBConnectionManager.is_authenticated()

            tokens = await _signup(_unique_email())
            assert SurrealDBConnectionManager.is_authenticated()
            assert SurrealDBConnectionManager.get_session_token() == tokens.access

            await SurrealDBConnectionManager.invalidate()
            assert not SurrealDBConnectionManager.is_authenticated()

            await SurrealDBConnectionManager.authenticate(tokens.access)
            assert SurrealDBConnectionManager.is_authenticated()

    @pytest.mark.asyncio
    async def test_store_false_mints_a_token_without_adopting_it(self) -> None:
        """Issuing a JWT for a web client must not change what *this* process runs as."""
        async with auth_client():
            tokens = await SurrealDBConnectionManager.signup(
                access=AUTH_ACCESS,
                variables={"email": _unique_email(), "pass": PASSWORD},
                store=False,
            )

            assert tokens.access
            assert SurrealDBConnectionManager.get_session_token() is None
            assert not SurrealDBConnectionManager.is_authenticated()

    @pytest.mark.asyncio
    async def test_unset_connection_forgets_the_session(self) -> None:
        async with auth_client():
            await _signup(_unique_email())
            assert SurrealDBConnectionManager.is_authenticated()

        # auth_client()'s teardown calls unset_connection(); no token may outlive it, or the
        # next test's first get_client() would replay a dead identity.
        assert not SurrealDBConnectionManager.is_authenticated()
        assert SurrealDBConnectionManager.get_session_token() is None
        assert SurrealDBConnectionManager.get_refresh_token() is None


class TestSessionPersistenceE2E:
    @pytest.mark.asyncio
    async def test_the_identity_survives_a_reconnect(self) -> None:
        """Without the replay this returns None: the new connection would be plain root, a
        silent privilege change the caller never asked for."""
        async with auth_client():
            email = _unique_email()
            await _signup(email)

            await SurrealDBConnectionManager.reconnect()

            info = await SurrealDBConnectionManager.info()
            assert info is not None and info["email"] == email

    @pytest.mark.asyncio
    async def test_the_identity_survives_a_dropped_client(self) -> None:
        """The case nobody writes on purpose: a loop ends, its client is dropped, and the next
        call rebuilds one (issue #163). It must come back as the same user."""
        async with auth_client():
            email = _unique_email()
            await _signup(email)

            await SurrealDBConnectionManager.close_connection()

            info = await SurrealDBConnectionManager.info()  # rebuilds the client
            assert info is not None and info["email"] == email

    @pytest.mark.asyncio
    async def test_a_revoked_token_fails_as_an_auth_error_not_a_connection_error(self) -> None:
        """A dead token is not a network problem, and reporting it as one sends people
        debugging their infrastructure. The connection is fine; only the identity is gone."""
        async with auth_client() as client:
            await _signup(_unique_email())
            # Regain root WITHOUT adopting root's token, so the record token stays the one
            # the next connection will replay.
            await SurrealDBConnectionManager.signin(username="root", password="root", store=False)
            await client.query(f"REMOVE ACCESS {AUTH_ACCESS} ON DATABASE;", {})

            # SurrealDbAuthenticationError and SurrealDbConnectionError are siblings, so
            # pinning the type here IS the guarantee that a dead token is not reported as a
            # network failure — which would send callers debugging their infrastructure.
            with pytest.raises(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.reconnect()

    @pytest.mark.asyncio
    async def test_a_revoked_token_is_dropped_and_the_connection_stays_usable(self) -> None:
        """Self-healing: the dead token is forgotten, so the very next call connects at the
        configured identity instead of failing forever."""
        async with auth_client() as client:
            await _signup(_unique_email())
            await SurrealDBConnectionManager.signin(username="root", password="root", store=False)
            await client.query(f"REMOVE ACCESS {AUTH_ACCESS} ON DATABASE;", {})

            with contextlib.suppress(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.reconnect()

            assert SurrealDBConnectionManager.get_session_token() is None
            recovered = await SurrealDBConnectionManager.get_client()
            await recovered.query("INFO FOR DB;", {})


REFRESH_ACCESS = "auth_acct_refresh"

DEFINE_REFRESH_ACCESS = f"""
DEFINE ACCESS OVERWRITE {REFRESH_ACCESS} ON DATABASE TYPE RECORD
  SIGNUP ( CREATE {AUTH_TABLE} SET email = $email, pass = crypto::argon2::generate($pass) )
  SIGNIN ( SELECT * FROM {AUTH_TABLE} WHERE email = $email AND crypto::argon2::compare(pass, $pass) )
  WITH REFRESH DURATION FOR TOKEN 15m, FOR SESSION 12h, FOR GRANT 30d;
"""


async def _define_refresh_access(client: Any) -> None:
    """Declare a WITH REFRESH access method, or skip on a server that cannot parse it.

    SurrealDB 2.6.x rejects the clause outright ("expected the experimental bearer access
    feature to be enabled"), so this is the capability probe for the whole class — the same
    adaptive-skip contract v0.9.0 uses for interactive transactions.
    """
    try:
        await client.query(DEFINE_REFRESH_ACCESS, {})
    except Exception as exc:
        # ONLY a parse failure means the feature is absent. Skipping on any exception would
        # turn a real 3.x regression — a permissions problem, a dropped connection, a future
        # syntax change — into a green run, which is exactly what the skip must never hide.
        message = str(exc).lower()
        if "bearer" not in message and "parse error" not in message:
            raise
        pytest.skip(f"DEFINE ACCESS … WITH REFRESH requires SurrealDB 3.x: {exc}")


async def _signup_refreshable(email: str) -> AuthTokens:
    return await SurrealDBConnectionManager.signup(access=REFRESH_ACCESS, variables={"email": email, "pass": PASSWORD})


class TestRefreshTokenE2E:
    @pytest.mark.asyncio
    async def test_a_with_refresh_access_method_issues_a_refresh_token(self) -> None:
        async with auth_client() as client:
            await _define_refresh_access(client)

            tokens = await _signup_refreshable(_unique_email())

            assert tokens.refresh, "3.x must issue a refresh token for a WITH REFRESH method"

    @pytest.mark.asyncio
    async def test_exchanging_a_refresh_token_restores_the_same_record(self) -> None:
        async with auth_client() as client:
            await _define_refresh_access(client)
            email = _unique_email()
            first = await _signup_refreshable(email)
            assert first.refresh is not None

            renewed = await SurrealDBConnectionManager.signin(access=REFRESH_ACCESS, refresh=first.refresh)

            assert renewed.access
            info = await SurrealDBConnectionManager.info()
            assert info is not None and info["email"] == email

    @pytest.mark.asyncio
    async def test_the_exchange_rotates_the_refresh_token(self) -> None:
        async with auth_client() as client:
            await _define_refresh_access(client)
            first = await _signup_refreshable(_unique_email())
            assert first.refresh is not None

            renewed = await SurrealDBConnectionManager.signin(access=REFRESH_ACCESS, refresh=first.refresh)

            assert renewed.refresh is not None
            assert renewed.refresh != first.refresh

    @pytest.mark.asyncio
    async def test_the_spent_refresh_token_is_rejected(self) -> None:
        """The sharpest footgun of the feature: an application that keeps the old value and
        drops the new one locks its user out permanently, with nothing raised at the moment
        it made the mistake."""
        async with auth_client() as client:
            await _define_refresh_access(client)
            first = await _signup_refreshable(_unique_email())
            assert first.refresh is not None
            await SurrealDBConnectionManager.signin(access=REFRESH_ACCESS, refresh=first.refresh)

            with pytest.raises(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.signin(access=REFRESH_ACCESS, refresh=first.refresh)

    @pytest.mark.asyncio
    async def test_the_exchange_replaces_both_stored_tokens(self) -> None:
        async with auth_client() as client:
            await _define_refresh_access(client)
            first = await _signup_refreshable(_unique_email())

            renewed = await SurrealDBConnectionManager.signin(access=REFRESH_ACCESS, refresh=first.refresh)

            assert SurrealDBConnectionManager.get_session_token() == renewed.access
            assert SurrealDBConnectionManager.get_refresh_token() == renewed.refresh

    @pytest.mark.asyncio
    async def test_store_false_leaves_the_stored_pair_alone(self) -> None:
        async with auth_client() as client:
            await _define_refresh_access(client)
            first = await _signup_refreshable(_unique_email())

            await SurrealDBConnectionManager.signin(access=REFRESH_ACCESS, refresh=first.refresh, store=False)

            assert SurrealDBConnectionManager.get_session_token() == first.access
            assert SurrealDBConnectionManager.get_refresh_token() == first.refresh

    @pytest.mark.asyncio
    async def test_a_bogus_refresh_token_raises_an_authentication_error(self) -> None:
        async with auth_client() as client:
            await _define_refresh_access(client)

            with pytest.raises(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.signin(access=REFRESH_ACCESS, refresh="surreal-refresh-not-a-real-grant")


class TestPublicExports:
    def test_auth_tokens_is_exported_from_the_package_root(self) -> None:
        import surreal_orm_lite

        assert surreal_orm_lite.AuthTokens is AuthTokens
        assert "AuthTokens" in surreal_orm_lite.__all__

    def test_the_authentication_error_is_exported_from_the_package_root(self) -> None:
        import surreal_orm_lite

        assert surreal_orm_lite.SurrealDbAuthenticationError is SurrealDbAuthenticationError
        assert "SurrealDbAuthenticationError" in surreal_orm_lite.__all__


#: A well-formed JWT the server will reject — as opposed to "not-a-jwt", which the SDK refuses
#: client-side on shape alone. Both must leave the connection usable.
FORGED_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJJRCI6ImZha2UifQ.bogussignature"


@pytest.mark.parametrize("scheme", ["ws", "http"])
class TestAuthSurvivesTheTransportE2E:
    """HTTP and WebSocket fail differently, so both are exercised here.

    The SDK's HTTP ``authenticate()`` assigns ``self.token`` **before** sending, while the
    WebSocket one never touches it. So on HTTP a rejected token stays stamped on the client
    and poisons every later request with a raw ``401`` — the ORM caches that client for the
    life of the event loop, which would leave an application permanently broken by the most
    ordinary failure this feature has.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_token", ["not-a-jwt", FORGED_JWT])
    async def test_a_failed_authenticate_leaves_the_connection_usable(self, scheme: str, bad_token: str) -> None:
        async with auth_client(scheme=scheme) as client:
            await _signup(_unique_email())

            with pytest.raises(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.authenticate(bad_token)

            # Identity-agnostic on purpose: any authenticated session can evaluate this, so a
            # failure here means the *connection* is broken, not that permissions are missing.
            assert await _client.query(client, "RETURN 1;", {}) == 1

    @pytest.mark.asyncio
    async def test_a_revoked_token_leaves_the_connection_usable_after_the_replay(self, scheme: str) -> None:
        async with auth_client(scheme=scheme) as client:
            await _signup(_unique_email())
            await SurrealDBConnectionManager.signin(username="root", password="root", store=False)
            await client.query(f"REMOVE ACCESS {AUTH_ACCESS} ON DATABASE;", {})

            with contextlib.suppress(SurrealDbAuthenticationError):
                await SurrealDBConnectionManager.reconnect()

            assert SurrealDBConnectionManager.get_session_token() is None
            recovered = await SurrealDBConnectionManager.get_client()
            assert await _client.query(recovered, "RETURN 1;", {}) == 1

    @pytest.mark.asyncio
    async def test_the_identity_survives_a_reconnect(self, scheme: str) -> None:
        async with auth_client(scheme=scheme):
            email = _unique_email()
            await _signup(email)

            await SurrealDBConnectionManager.reconnect()

            info = await SurrealDBConnectionManager.info()
            assert info is not None and info["email"] == email


class TestClearSession:
    @pytest.mark.asyncio
    async def test_forgets_the_tokens_without_touching_the_connection(self) -> None:
        async with auth_client() as client:
            await _signup(_unique_email())
            assert SurrealDBConnectionManager.is_authenticated()

            SurrealDBConnectionManager.clear_session()

            assert not SurrealDBConnectionManager.is_authenticated()
            assert SurrealDBConnectionManager.get_session_token() is None
            assert SurrealDBConnectionManager.get_refresh_token() is None
            # The live session is untouched — only the replay is forgotten.
            assert await _client.query(client, "RETURN $auth.email;", {}) is not None

    @pytest.mark.asyncio
    async def test_set_connection_drops_a_token_from_another_server(self) -> None:
        """A JWT is bound to a server, namespace, database and access method. Re-pointing the
        manager must not carry it over, or the next connection replays a foreign identity and
        the failure surfaces from an unrelated ORM call."""
        async with auth_client():
            await _signup(_unique_email())
            assert SurrealDBConnectionManager.is_authenticated()

            _connect()  # same call an application makes to re-point the manager

            assert SurrealDBConnectionManager.get_session_token() is None
