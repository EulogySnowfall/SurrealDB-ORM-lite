"""Model-level authentication — ``AuthenticatedUserMixin`` (v0.17.0).

Where v0.16.0 authenticates the *connection*, this authenticates a *model*: a user model
declares how it is signed in, renders its own ``DEFINE ACCESS`` statement, and hands back
hydrated instances instead of bare tokens.

Every call here runs on its own short-lived connection
(:meth:`SurrealDBConnectionManager.ephemeral_client`), so signing a record user in does **not**
re-identify the client every other model shares — the footgun v0.16.0 documents at length. Pass
``bind=True`` to opt into that older, process-wide behaviour.

The embedded engine (v0.25.0: ``mem://``, ``surrealkv://<path>`` …) has a single session per
database, so it has no short-lived connection to offer: there, ``bind=True`` is required, and the
exchange runs on the shared session — one call at a time (concurrent calls, and the connection-level
``signin``/``signup``/``authenticate``/``invalidate`` holding the same session, are serialised; the
last one wins), the record checked before the token is adopted, the previous session put back when
anything fails — except, as on a server, a ``signup``/``signin`` that succeeded but whose record does
not fit the model: the session stays signed in as that record, and the error says so. (A ``refresh``
cannot succeed there: the engine's SurrealQL does not parse ``WITH REFRESH``.)

This is a leaf module: it imports ``connection_manager`` and ``auth`` at runtime (and, for the
access table, ``schema`` and ``types``, v0.34.0) and ``model_base`` only for typing, which keeps
the package acyclic (``connection_manager`` already imports ``auth``, so the mixin could not live
there).
"""

import logging
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar

from pydantic import AliasChoices, AliasPath, ValidationError

from . import cache as _cache
from . import encoding as _encoding
from .auth import AuthTokens, build_auth_payload, wrap_auth_error
from .connection_manager import SurrealDBConnectionManager
from .embedded import model_auth_unsupported
from .exceptions import SurrealDbAuthenticationError, SurrealDbError
from .schema import AccessParts, TableClauses, access_statement, declared_clauses, signup_excluded_refused
from .transaction import Transaction
from .types import SchemaMode
from .utils import apply_ddl_statements, validate_alias_name, validate_field_name

if TYPE_CHECKING:  # pragma: no cover
    from typing import Self

__all__ = ["AuthResult", "AuthenticatedUserMixin"]

logger = logging.getLogger(__name__)

_M = TypeVar("_M")

#: SurrealQL password-hashing families. The access method calls
#: ``crypto::<algorithm>::generate`` / ``::compare``, so an unknown value would only fail
#: server-side, buried in a DDL string — caught here instead.
# The range of a SurrealDB integer record id (i64): a float key outside it is refused by signup() (#352).
_I64_MIN = -(2**63)
_I64_END = 2**63

_HASH_ALGORITHMS = frozenset({"argon2", "bcrypt", "pbkdf2", "scrypt"})

#: A SurrealQL duration literal (``15m``, ``12h``, ``30d``). Durations are interpolated into the
#: ``DEFINE ACCESS`` statement, which ``define_access()`` runs on the root-authenticated shared
#: client — so, like every other interpolated value here, they are validated rather than trusted.
#: A model config assembled from settings or environment is not an exotic pattern.
_DURATION_RE = re.compile(r"^\d+(ns|us|ms|s|m|h|d|w|y)$")

#: The table permissions of v0.17.0's access table, for a model that declares none: a record user selects and updates
#: its own record (without ``select`` a signin succeeds but ``info()`` returns nothing); SIGNUP creates it, so
#: ``create`` and ``delete`` are ``NONE``. ``_ACCESS_RULES`` is v0.17.0's text, ``_ACCESS_PERMISSIONS`` the same rules
#: as the four-operation map the model table DDL writes (v0.34.0).
_ACCESS_RULES = "FOR select, update WHERE id = $auth.id"
_ACCESS_PERMISSIONS = MappingProxyType(
    {"select": "WHERE id = $auth.id", "create": "NONE", "update": "WHERE id = $auth.id", "delete": "NONE"}
)


def _alias_keys(alias: str | AliasPath | AliasChoices | None) -> set[str]:
    """The top-level keys of a record a ``validation_alias`` reads: the string, the first key of an
    ``AliasPath``, those of each ``AliasChoices`` choice."""
    if isinstance(alias, str):
        return {alias}
    if isinstance(alias, AliasPath):
        return {alias.path[0]} if alias.path and isinstance(alias.path[0], str) else set()
    if isinstance(alias, AliasChoices):
        return {key for choice in alias.choices for key in _alias_keys(choice)}
    return set()


def _declared_keys(model: Any) -> frozenset[str]:
    """Every top-level key under which *model* reads a field: its name, ``alias`` and validation aliases.

    These come from the model, never from the record, so naming one quotes nothing from the record.
    """
    keys: set[str] = set()
    for name, field in getattr(model, "model_fields", {}).items():
        keys.add(name)
        if field.alias:
            keys.add(field.alias)
        keys |= _alias_keys(field.validation_alias)
    return frozenset(keys)


def _misfit_details(exc: Exception, model: Any) -> str:
    """Which fields of a record do not fit *model*, without anything taken from the record.

    Each top-level field a Pydantic ``ValidationError`` reports, once and in order, with Pydantic's
    error codes (``nickname: missing; prefs: int_parsing``). A field is named only by a key *model*
    declares (a field name, ``alias`` or validation alias, :func:`_declared_keys`): the first part of
    ``loc`` is otherwise a key of the record — an extra the model forbids (``extra="forbid"``), a typed
    extra (``extra="allow"`` with ``__pydantic_extra__``), a dict a model validator validates itself —
    and is listed as ``(undeclared field)``. A key the model forbids is that placeholder too, even one
    spelled like a declared name; inside a declared field (a sub-model that forbids it), the field is
    named. ``(record)`` is an error of the whole record (a model validator). Nothing else is read from
    the error: a deeper ``loc`` part can be a key of the record, and a message can quote one of its
    values (an unknown discriminator tag, a validator's own text). Any other exception is named by its
    type alone, since its text may quote the record too.
    """
    if isinstance(exc, ValidationError):
        declared = _declared_keys(model)
        codes: dict[str, list[str]] = {}
        for error in exc.errors(include_url=False, include_context=False, include_input=False):
            loc = error["loc"]
            if not loc:
                field = "(record)"
            elif loc[0] in declared and not (error["type"] == "extra_forbidden" and len(loc) == 1):
                field = str(loc[0])
            else:
                field = "(undeclared field)"
            field_codes = codes.setdefault(field, [])
            if error["type"] not in field_codes:
                field_codes.append(error["type"])
        if codes:
            return "; ".join(f"{field}: {', '.join(types)}" for field, types in codes.items())
    return type(exc).__name__


@dataclass(frozen=True)
class AuthResult(Generic[_M]):
    """A model instance together with the tokens the server issued for it.

    ``user`` is hydrated from the record the server reports for the new session, so it carries
    the server-generated id — and, because SurrealDB returns the stored record verbatim, the
    **password hash** rather than the plaintext that was submitted.

    The repr keeps the **JWT** out of logs, tracebacks and pytest assertion diffs, by
    delegating to :class:`AuthTokens`. It does not redact ``user``: that renders the model's own
    repr, so the password field's stored hash is visible there. A hash is not a plaintext, but
    do not treat this repr as safe to publish wholesale.

    ``token`` and ``refresh_token`` read ``tokens.access`` and ``tokens.refresh`` (v0.51.0, the full
    SurrealDB-ORM's names). The result is also **backward-compatible** with the full ORM's
    ``tuple[User, str]``: it unpacks, indexes and sizes as the pair ``(user, access token)``::

        # Recommended
        result = await User.signin(email="a@b.com", password="secret")
        result.user           # User instance
        result.token          # JWT access token
        result.refresh_token  # refresh token (SurrealDB 3.x, WITH REFRESH), else None

        # Backward-compatible (as the full SurrealDB-ORM)
        user, token = await User.signin(email="a@b.com", password="secret")

    ``result[0]`` is the user and ``result[1]`` the access token; any other index raises
    :class:`IndexError`. Unlike the repr, ``list(result)`` and ``result[1]`` hold the access token
    **in clear**: do not log them.
    """

    # Declared here rather than with ``slots=True``: on Python 3.11 the frozen ``__setattr__`` of a
    # ``slots=True`` dataclass raises ``TypeError`` instead of ``AttributeError`` for the properties.
    # ``__getstate__``/``__setstate__`` keep copy and pickle working, as ``slots=True`` does.
    __slots__ = ("user", "tokens")

    user: _M
    tokens: AuthTokens

    def __getstate__(self) -> tuple[Any, AuthTokens]:
        """The field values, for copy and pickle."""
        return (self.user, self.tokens)

    def __setstate__(self, state: tuple[Any, AuthTokens]) -> None:
        """Restore the field values of :meth:`__getstate__` on a frozen instance."""
        object.__setattr__(self, "user", state[0])
        object.__setattr__(self, "tokens", state[1])

    @property
    def token(self) -> str:
        """The JWT access token (``tokens.access``)."""
        return self.tokens.access

    @property
    def refresh_token(self) -> str | None:
        """The refresh token (``tokens.refresh``): SurrealDB 3.x with ``WITH REFRESH``, else ``None``."""
        return self.tokens.refresh

    def __iter__(self) -> Iterator[Any]:
        """Yield ``user``, then the access token: ``user, token = result``."""
        yield self.user
        yield self.tokens.access

    def __getitem__(self, index: int) -> Any:
        """``result[0]`` is the user, ``result[1]`` the access token.

        :raises IndexError: for any other index, negative indexes and slices included.
        """
        if index == 0:
            return self.user
        if index == 1:
            return self.tokens.access
        raise IndexError(f"AuthResult index out of range: {index}")

    def __len__(self) -> int:
        """2: the result sizes as the pair ``(user, access token)``."""
        return 2


class AuthenticatedUserMixin:
    """Give a :class:`BaseSurrealModel` subclass signup / signin / authenticate / refresh.

    Mix it in **before** the base class so its classmethods take precedence::

        class User(AuthenticatedUserMixin, BaseSurrealModel):
            model_config = SurrealConfigDict(access_name="account")

            id: str | None = None
            email: str
            password: str

        await User.define_access()                       # once, at start-up
        result = await User.signup(email=…, password=…)  # → AuthResult[User]

    The model must satisfy the ORM's standing contract of declaring either an ``id`` field or
    a ``primary_key`` — otherwise the instance these methods return cannot be constructed at
    all. Prefer the ``id`` field here: SIGNUP lets the server mint the record id, and this is
    what receives it. Configure ``primary_key`` instead when the identity *is* a column (say
    the e-mail address), and the SIGNUP clause will set the record id from it (``id = $email``)
    accordingly — the same statement on SurrealDB 3.x, 2.x and the embedded engine.
    """

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    @classmethod
    def _auth_setting(cls, key: str, default: Any) -> Any:
        """Read one auth key from ``model_config``, falling back to *default*."""
        config = getattr(cls, "model_config", None) or {}
        value = config.get(key, None)
        return default if value is None else value

    @classmethod
    def _model_field_names(cls) -> list[str]:
        """This model's Pydantic field names, excluding computed ones.

        Computed fields come from ``get_computed_fields()`` — model_base calls it "the single
        source of truth every write path consults", and reading the backing attribute directly
        would let a future rename silently start writing computed fields into SIGNUP.
        """
        fields = getattr(cls, "model_fields", {}) or {}
        computed = cls.get_computed_fields()  # type: ignore[attr-defined]
        return [name for name in fields if name not in computed]

    @classmethod
    def get_access_name(cls) -> str:
        """Name of the ``DEFINE ACCESS`` method; defaults to ``<table>_access``."""
        table = cls.get_table_name()  # type: ignore[attr-defined]
        name = str(cls._auth_setting("access_name", f"{table}_access"))
        validate_alias_name(name)
        return name

    @classmethod
    def _auth_field(cls, key: str, default: str) -> str:
        """Resolve a config key naming a model field, and prove the field exists.

        A typo here would otherwise ship into a ``DEFINE ACCESS`` statement and surface much
        later as a signin that simply never matches anybody.
        """
        name = str(cls._auth_setting(key, default))
        validate_field_name(name)
        known = cls._model_field_names()
        if name not in known:
            raise ValueError(f"{key}={name!r} is not a field of {cls.__name__}. Known fields: {', '.join(known)}.")
        return name

    @classmethod
    def get_identifier_field(cls) -> str:
        """Field a user signs in with — defaults to ``email``."""
        return cls._auth_field("identifier_field", "email")

    @classmethod
    def get_password_field(cls) -> str:
        """Field holding the password hash — defaults to ``password``."""
        return cls._auth_field("password_field", "password")

    @classmethod
    def _auth_duration(cls, key: str, default: str) -> str:
        """Resolve a duration config key, and prove it is a bare SurrealQL duration literal."""
        value = str(cls._auth_setting(key, default))
        if not _DURATION_RE.match(value):
            raise ValueError(f"{key}={value!r} is not a SurrealQL duration literal (e.g. '15m', '12h', '30d').")
        return value

    @classmethod
    def _get_algorithm(cls) -> str:
        """The ``crypto::`` hashing family the access method uses."""
        algorithm = str(cls._auth_setting("auth_algorithm", "argon2"))
        if algorithm not in _HASH_ALGORITHMS:
            raise ValueError(
                f"auth_algorithm={algorithm!r} is not a SurrealQL hashing family. "
                f"Choose one of: {', '.join(sorted(_HASH_ALGORITHMS))}."
            )
        return algorithm

    # ------------------------------------------------------------------
    # DDL
    # ------------------------------------------------------------------

    @classmethod
    def _signup_fields(cls) -> list[str]:
        """Fields the SIGNUP clause writes: every client-owned field except ``id``.

        Server-owned columns are excluded for the same reason ``save()`` omits them: SIGNUP is
        a ``CREATE``, so listing ``created_at = $created_at`` would overwrite the column's
        server-side ``DEFAULT`` with whatever the caller passed — usually ``NONE`` — and
        ``_auth_variables(require_all=True)`` would additionally force every caller to supply a
        value the server is supposed to mint. ``get_server_fields()`` covers computed fields
        too, so this subsumes the exclusion it replaces.
        """
        server_owned = cls.get_server_fields()  # type: ignore[attr-defined]
        return [name for name in cls._model_field_names() if name != "id" and name not in server_owned]

    @classmethod
    def _signup_fields_excluded(cls) -> list[str]:
        """The fields SIGNUP writes that ``Field(exclude=True)`` keeps out of ``model_dump()``, in declaration order
        (#296, #299).

        SIGNUP writes every field of :meth:`_signup_fields`, while ``update()`` and ``upsert()`` replace the stored
        record with what ``model_dump()`` writes, whatever the table's schema mode — so they drop these values (a
        password hash, and every later signin fails), or a required column refuses them —, and the model table DDL
        defines the columns ``model_dump()`` writes (``model_ddl.model_columns()`` skips the same fields), so on a
        ``SCHEMAFULL`` table these have no column: SurrealDB 3.x refuses the signup, 2.x drops their values.
        :meth:`_refuse_signup_fields_excluded` refuses such a model (SG1).
        """
        fields = getattr(cls, "model_fields", {}) or {}
        return [name for name in cls._signup_fields() if fields[name].exclude is True]

    @classmethod
    def _refuse_signup_fields_excluded(cls) -> None:
        """SG1 (#296, #299, #310): refuse a model with a field SIGNUP writes that ``Field(exclude=True)`` keeps out of
        ``model_dump()`` (:meth:`_signup_fields_excluded`), whatever its schema mode. Pure:
        ``BaseSurrealModel._table_ddl()`` (behind ``table_ddl()`` and ``define_table()``), :meth:`access_ddl` (behind
        :meth:`define_access`, with or without the table), :meth:`_auth_variables` (behind :meth:`signup` and
        :meth:`signin`), :meth:`authenticate`, :meth:`refresh`, and ``update()`` and ``upsert()`` (through
        ``BaseSurrealModel._reject_signup_excluded()``, with or without ``tx``, before any signal and before the table
        is noted on the transaction, #315) call it before any request: whichever call loads the record —
        ``authenticate()``, a ``get()``, a signup by another client —, ``update()`` and ``upsert()`` would drop the
        stored hash.

        Raises:
            TypeError: naming the model and those fields, in declaration order (``schema.signup_excluded_refused()``).
        """
        excluded = cls._signup_fields_excluded()
        if excluded:
            raise TypeError(signup_excluded_refused(cls.__name__, excluded))

    @classmethod
    def _signup_primary_key(cls) -> str | None:
        """The primary key SIGNUP builds the record id from, or ``None`` for a server id.

        The key has to be *bindable*: SIGNUP renders ``CREATE <table> SET id = $pk, …``, so a key
        that is not among the fields signup sends would evaluate to ``id = NONE`` and have the
        server mint a random record id — one no ``objects().get(<key>)`` addresses.
        ``primary_key="id"`` is the trap — ``id`` is deliberately excluded from the signup
        payload (the server mints it), so it can never be bound. Caught here, at render time,
        rather than on every signup.
        """
        primary_key = cls.get_index_primary_key()  # type: ignore[attr-defined]
        if primary_key is None:
            return None
        validate_field_name(primary_key)
        if primary_key not in cls._signup_fields():
            if primary_key == "id":
                raise ValueError(
                    f"{cls.__name__} sets primary_key='id', which model-level auth cannot use: "
                    f"SIGNUP lets the server mint the record id, so $id is never bound. Drop "
                    f"primary_key and declare an `id` field instead, or point primary_key at a "
                    f"real column such as the identifier field."
                )
            raise ValueError(
                f"{cls.__name__} sets primary_key={primary_key!r}, which is not a field signup "
                f"can bind. Known signup fields: {', '.join(cls._signup_fields())}."
            )
        return str(primary_key)

    @classmethod
    def _schemafull_access(cls) -> bool:
        """Whether the access table goes through the model table DDL (v0.34.0): the model's schema mode is
        ``SCHEMAFULL`` — declared, or ``TableType.USER`` —, read by ``get_schema_mode()`` as ``define_table()`` reads
        it. Such a table refuses (SurrealDB 3.x) or empties (2.x, the embedded engine) the record SIGNUP creates unless
        its fields are defined."""
        return cls.get_schema_mode() is SchemaMode.SCHEMAFULL  # type: ignore[attr-defined]

    @classmethod
    def _access_table_clauses(cls) -> TableClauses:
        """The table clauses of a ``SCHEMAFULL`` access table (v0.34.0): those the model declares, with the access's
        permissions when it declares none — written even over stored ones, as v0.17.0 always did."""
        clauses: TableClauses = cls._declared_table_clauses()  # type: ignore[attr-defined]
        return clauses if clauses.permissions is not None else replace(clauses, permissions=_ACCESS_PERMISSIONS)

    @classmethod
    def _access_table_statement(cls, table: str, clause: str) -> str:
        """v0.17.0's table statement with the clauses the model declares, for a model whose schema mode is not
        ``SCHEMAFULL`` (v0.34.0): ``DEFINE TABLE <clause> <table>[ TYPE NORMAL | TYPE ANY] SCHEMALESS[ COMMENT
        '…'][ CHANGEFEED …] PERMISSIONS <rules>;`` — the table name unquoted, the type clause only when ``table_type``
        is declared, the declared permissions else v0.17.0's. A model declaring none of these keys gets v0.17.0's text
        byte for byte. The values were checked when the class was defined. Pure."""
        declared: TableClauses = cls._declared_table_clauses()  # type: ignore[attr-defined]
        parts: list[str] = []
        if cls._auth_setting("table_type", None) is not None:
            parts.append(cls._table_head())  # type: ignore[attr-defined]
        parts += declared_clauses(replace(declared, schema_mode=SchemaMode.SCHEMALESS.value))
        if declared.permissions is None:
            parts.append(f"PERMISSIONS {_ACCESS_RULES}")
        return f"DEFINE TABLE {clause} {table} {' '.join(parts)};"

    @classmethod
    def access_ddl(cls, *, overwrite: bool = True, with_table: bool = True) -> list[str]:
        """Render this model's authentication DDL. Pure — it touches no database.

        Returns the table's statements followed by the ``DEFINE ACCESS`` one, so the result can
        be printed, diffed, or fed to a migration before anything is applied.

        The table is included **by default**, and deliberately so. Without
        ``PERMISSIONS FOR select WHERE id = $auth.id`` a signin succeeds and ``$auth`` is set,
        yet ``info()`` quietly returns nothing — the sharpest gotcha of connection-level auth
        (v0.16.0). A model-level API that promises an instance cannot walk into it, so the
        permission ships with the access method.

        The table follows the model's schema mode, as ``define_table()`` reads it (v0.34.0). A
        model whose schema mode is ``SCHEMAFULL`` — ``schema_mode=SchemaMode.SCHEMAFULL`` or
        ``table_type=TableType.USER`` — gets a ``SCHEMAFULL`` table with one ``DEFINE FIELD`` per
        field (``table_ddl()``'s statements, with the access's permissions unless it declares its
        own), since such a table refuses or empties the record SIGNUP creates unless its fields
        are defined; every other model gets v0.17.0's ``SCHEMALESS`` table statement, with the
        comment, change feed, permissions and ``TYPE`` clause it declares — v0.17.0's text when it
        declares none. Any call order with ``define_table()`` converges on the schema mode, the
        fields and the permissions. Not on the table type of a model that declares no
        ``table_type`` and whose schema mode is not ``SCHEMAFULL`` (neither key, say): this
        statement writes no ``TYPE``, which SurrealDB stores as ``TYPE ANY``, while
        ``define_table()`` writes ``TYPE NORMAL``, so calling both changes the type each time.
        Declaring ``table_type`` gives both the same type.

        A model with a ``primary_key`` has SIGNUP create the record whose id is the key:
        ``CREATE <table> SET id = $<key>, …``, the assignment first (#338). The statements are
        the same for SurrealDB 3.x, 2.x and the embedded engine — a function building the id
        would not be: 3.x refuses ``type::thing`` at ``DEFINE``, and 2.x reads
        ``type::record(table, key)`` as a type check that fails every signup.

        The access statement is ``schema.access_statement()`` of the model's
        :meth:`_access_parts` (v0.38.0), so a migration of the model's access writes the same
        text.

        Args:
            overwrite: ``True`` (default) emits ``OVERWRITE`` — the model is the source of
                truth, so re-running converges the database onto the code. ``False`` emits
                ``IF NOT EXISTS``, which never disturbs an existing definition.
            with_table: emit the table's statements. Pass ``False`` when you manage the table
                yourself (wider permissions, say) — then make sure the record can still select
                itself; a model whose schema mode is ``SCHEMAFULL`` gets its fields from
                ``define_access()``.

        Returns:
            The table's statements — the table statement, then, for a model whose schema mode
            is ``SCHEMAFULL``, one ``DEFINE FIELD`` per field — and the access statement last;
            the access statement alone with ``with_table=False``.

        Raises:
            TypeError: with ``with_table=True``, a ``TableType.USER`` model with
                ``extra="allow"`` (its ``SCHEMAFULL`` table refuses or drops the fields the
                model does not declare), or, for a model whose schema mode is ``SCHEMAFULL``,
                an *overwrite* that is not a ``bool``; then, whatever the schema mode and
                *with_table*, a field SIGNUP writes that ``Field(exclude=True)`` keeps out of
                ``model_dump()``: ``update()`` and ``upsert()`` replace the record with what
                ``model_dump()`` writes, so on any table (``SCHEMALESS``, or defined by hand)
                they would drop the value — a password hash, failing every later signin — or
                be refused by a required column, and a ``SCHEMAFULL`` table would not define
                the field (SurrealDB 3.x would refuse every signup, 2.x drop the value). The
                message names the model and the fields, in declaration order; ``table_ddl()``,
                ``define_table()``, :meth:`define_access`, :meth:`signup`, :meth:`signin`,
                :meth:`authenticate`, :meth:`refresh`, ``update()`` and ``upsert()`` refuse that
                model too (``schema.signup_excluded_refused()``), the last two before any signal,
                with or without ``tx`` — leaving nothing on the transaction (#315). Remove
                ``exclude=True`` and pass ``exclude=`` to ``model_dump()`` where you serialise
                the model.
            ValueError: an auth key naming no field of the model, an unknown hashing family or
                duration, a primary key SIGNUP cannot bind; with ``with_table=True`` and a
                ``SCHEMAFULL`` schema mode, a ``FLEXIBLE`` request on a kind without an object
                or a computed field's expression that is not SurrealQL the ORM can embed.

        Note:
            ``WITH REFRESH`` is rendered on both DB lines because this is a pure string
            renderer; **SurrealDB 2.6.x cannot parse it**, so applying it there fails. See
            :meth:`define_access`.

        Example:
            >>> User.access_ddl(with_table=False)
            ["DEFINE ACCESS OVERWRITE account ON DATABASE TYPE RECORD SIGNUP ( ... );"]
        """
        table = cls.get_table_name()  # type: ignore[attr-defined]
        validate_alias_name(table)
        # The checks of _access_parts() that come before the table's statements, in their order (each pure).
        cls.get_identifier_field()
        cls.get_password_field()
        cls._get_algorithm()
        cls.get_access_name()
        clause: Literal["OVERWRITE", "IF NOT EXISTS"] = "OVERWRITE" if overwrite else "IF NOT EXISTS"

        statements: list[str] = []
        if with_table and cls._schemafull_access():
            # The model table DDL's refusals, UX1 then SG1 included.
            table_ddl: list[str] = cls._table_ddl(overwrite, cls._access_table_clauses())  # type: ignore[attr-defined]
            statements.extend(table_ddl)
        elif with_table:
            statements.append(cls._access_table_statement(table, clause))
        statements.append(access_statement(cls._access_parts(), clause=clause))
        return statements

    @classmethod
    def _access_parts(cls) -> AccessParts:
        """The parts of this model's ``DEFINE ACCESS`` statement (v0.38.0): what :meth:`access_ddl` writes through
        ``schema.access_statement()``, and what a migration of the model's access holds. Pure.

        The checks of :meth:`access_ddl`, in its order: the table name, the identifier and password fields, the hashing
        family, the access name, SG1 (a field SIGNUP writes that ``Field(exclude=True)`` keeps out of
        ``model_dump()``, whatever the schema mode), the primary key SIGNUP binds, then the durations — the grant's
        only with ``with_refresh``.

        Raises:
            TypeError: SG1 (``schema.signup_excluded_refused()``).
            ValueError: an auth key naming no field of the model, an unknown hashing family or duration, a primary key
                SIGNUP cannot bind.
        """
        table = cls.get_table_name()  # type: ignore[attr-defined]
        validate_alias_name(table)
        identifier = cls.get_identifier_field()
        password = cls.get_password_field()
        algorithm = cls._get_algorithm()
        access = cls.get_access_name()
        # SG1 whatever the schema mode and with_table (#299): update() and upsert() would drop what SIGNUP wrote.
        cls._refuse_signup_fields_excluded()

        # The record id follows the model's primary key, because the rest of the ORM does: a
        # random id here would leave User.objects().get(email=…) addressing a record the
        # signup never wrote. It is assigned from the bound key (`id = $<key>`, first item of
        # the SET), not built with a function: SurrealDB 3.x refuses `type::thing` at DEFINE,
        # and 2.x reads `type::record(table, key)` as a type check that fails every signup
        # (#338), while the assignment gives the record id `<table>:<key>` on both lines and on
        # the embedded engine.
        primary_key = cls._signup_primary_key()
        signup_fields = {} if primary_key is None else {"id": f"${primary_key}"}

        # Column on the left of each assignment, bound variable on the right: the variable
        # keeps the Python name the caller passes as a keyword argument, while the column is
        # what the rest of the ORM reads and writes (v0.18.0). Rendering the Python name on
        # both sides would make SIGNUP write `password` while save()/merge() write
        # `password_hash` — signin would then keep validating against a hash no ORM write ever
        # updates.
        to_column = cls.to_db_field  # type: ignore[attr-defined]
        for name in cls._signup_fields():
            signup_fields[to_column(name)] = f"crypto::{algorithm}::generate(${name})" if name == password else f"${name}"

        with_refresh = bool(cls._auth_setting("with_refresh", False))
        duration_token = cls._auth_duration("auth_duration_token", "15m")
        duration_session = cls._auth_duration("auth_duration_session", "12h")
        return AccessParts(
            name=access,
            table=table,
            signup_fields=signup_fields,
            signin_where=(
                f"{to_column(identifier)} = ${identifier} AND crypto::{algorithm}::compare({to_column(password)}, ${password})"
            ),
            duration_token=duration_token,
            duration_session=duration_session,
            duration_grant=cls._auth_duration("auth_duration_grant", "30d") if with_refresh else None,
            with_refresh=with_refresh,
        )

    @classmethod
    @_cache.invalidates("cls", records=False)
    async def define_access(
        cls,
        *,
        overwrite: bool = True,
        with_table: bool = True,
        tx: Transaction | None = None,
    ) -> list[str]:
        """Apply this model's authentication DDL, and return the statements applied.

        Safe at application start-up: with the default ``overwrite=True`` it is idempotent and
        converges the database onto the model.

        Unlike every other method here, this runs on the **shared** connection and is DDL, so it
        needs an identity allowed to define access methods — typically the root user
        ``set_connection()`` configured. Calling it after a ``bind=True`` signin has re-identified
        that connection as a record user will fail on permissions.

        Statements run one per call so a failure can name the offending one. The two server
        lines raise different SDK exceptions for the same bad DDL, so both are normalised to
        :class:`SurrealDbError`.

        The table follows the model's schema mode (v0.34.0, see :meth:`access_ddl`). A model
        whose schema mode is ``SCHEMAFULL`` gets its table as ``define_table()`` applies it —
        ``INFO FOR DB`` once and, for a table that exists, ``INFO FOR TABLE`` once, before any
        DDL; its guards, naming ``define_access()``; the clauses and field clauses it does not
        declare kept — with the access's permissions unless it declares its own, then the access
        statement. Every other model applies v0.17.0's two statements, whose ``OVERWRITE``
        resets the table clauses it does not write; when it declares ``permissions``, the table
        statement is applied on its own first, and a refusal names the table, never the rules.
        Any call order with ``define_table()`` converges on the schema mode, the fields and the
        permissions, so neither needs the other first. A model that declares no ``table_type``
        and whose schema mode is not ``SCHEMAFULL`` gets no ``TYPE`` here (SurrealDB stores
        ``TYPE ANY``) and ``TYPE NORMAL`` from ``define_table()``, so calling both changes the
        table's type each time; declaring ``table_type`` keeps one type.

        Args:
            overwrite: see :meth:`access_ddl`.
            with_table: see :meth:`access_ddl`.
            tx: optional transaction to run the DDL in. On a buffered transaction (HTTP or
                SurrealDB 2.6.x) the statements are deferred to commit, so a rejected clause
                surfaces there rather than here. For a model whose schema mode is
                ``SCHEMAFULL`` the reads still see committed state, before anything is queued.

        Returns:
            The statements applied (or queued): the table's — for a model whose schema mode is
            ``SCHEMAFULL``, the table and its fields as written over what exists — then the
            access statement.

        Raises:
            TypeError: see :meth:`access_ddl` — before any request, a field SIGNUP writes that
                ``Field(exclude=True)`` keeps out of ``model_dump()`` included, whatever the
                schema mode and *with_table*.
            ValueError: see :meth:`access_ddl` — before any request.
            SurrealDbError: if the server rejects a statement. The most likely cause on
                **SurrealDB 2.6.x** is ``with_refresh=True``: that line cannot parse
                ``WITH REFRESH`` at all, and the message says so. For a model whose schema
                mode is ``SCHEMAFULL``, also ``define_table()``'s refusals, naming
                ``define_access()``: *tx* belongs to another connection — before any request;
                the table is a materialized view or a relation table, or a table or field
                definition cannot be read back or carried — before any DDL.
        """
        # Pure, and first: every refusal of the model itself (UX1 included) comes before any request.
        statements = cls.access_ddl(overwrite=overwrite, with_table=with_table)
        # Gated on the model's own flag, not on the rendered text: a model with a field named
        # `refresh_token` puts "refresh" in the SIGNUP clause without asking for the feature,
        # and would otherwise collect a misleading "3.x required" hint on any rejection.
        hint = ""
        if cls._auth_setting("with_refresh", False):
            hint = (
                " Note: WITH REFRESH requires SurrealDB 3.x; 2.6.x cannot parse it. "
                "Set with_refresh=False to support both lines."
            )
        if with_table and cls._schemafull_access():
            # The model table DDL: its reads, guards and carried clauses, then the access statement.
            applied: list[str] = await cls._define_table(  # type: ignore[attr-defined]
                overwrite=overwrite, tx=tx, method="define_access", clauses=cls._access_table_clauses()
            )
            client = await cls._connection_manager().get_client()  # type: ignore[attr-defined]
            access = await apply_ddl_statements(statements[-1:], client=client, tx=tx, what="access", hint=hint)
            return [*applied, *access]
        # Cheap even inside a transaction: get_client() returns the already-connected client.
        client = await cls._connection_manager().get_client()  # type: ignore[attr-defined]
        if with_table and cls._auth_setting("permissions", None) is not None:
            # Declared rules are never quoted in a refusal: the table statement on its own, named by its table.
            table = statements[0]
            await apply_ddl_statements(
                [table],
                client=client,
                tx=tx,
                what="table",
                classify=True,
                subjects=[repr(cls.get_table_name())],  # type: ignore[attr-defined]
            )
            access = await apply_ddl_statements(statements[1:], client=client, tx=tx, what="access", hint=hint)
            return [table, *access]
        return await apply_ddl_statements(statements, client=client, tx=tx, what="access", hint=hint)

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    @classmethod
    def _auth_variables(cls, action: str, values: dict[str, Any], *, require_all: bool) -> dict[str, Any]:
        """Validate caller kwargs against the model, and bind the access method's variables.

        Every field named in the SIGNUP clause must be bound, or the server has no value for a
        ``$variable`` it references — so absent optional fields are sent as ``None`` explicitly
        rather than omitted.

        First of all, SG1 (#299): a model with a field SIGNUP writes that ``Field(exclude=True)``
        keeps out of ``model_dump()`` is refused, so an access defined by hand cannot leave a
        stored record that ``update()`` or ``upsert()`` would strip of its hash.

        On SIGNUP, the primary key's value becomes the record id: ``None`` (#349) and a float that is
        not an integer within the 64-bit range (#352 — SurrealDB 2.x truncates ``1.5`` to ``:1`` and
        saturates ``1e19`` to ``:9223372036854775807``, 3.x refuses both) raise ``ValueError`` before
        the exchange.
        """
        cls._refuse_signup_fields_excluded()
        known = set(cls._signup_fields())
        unknown = sorted(set(values) - known)
        if unknown:
            raise ValueError(
                f"{cls.__name__}.{action}() got {', '.join(repr(k) for k in unknown)}, "
                f"which {'is' if len(unknown) == 1 else 'are'} not a field of the model. "
                f"Known fields: {', '.join(sorted(known))}."
            )

        identifier = cls.get_identifier_field()
        password = cls.get_password_field()
        for required in (identifier, password):
            # `is None`, not falsiness: 0, "" and False are values a caller may legitimately
            # have passed (an integer identifier field, say), and refusing them as "missing"
            # would reject a credential that was in fact supplied.
            if values.get(required) is None:
                raise ValueError(f"{cls.__name__}.{action}() requires {required}=.")

        if not require_all:
            return {identifier: values[identifier], password: values[password]}

        # Every field the SIGNUP clause names must be bound. Resolving that here — against the
        # model's own defaults, and refusing an omitted required field *before* the exchange —
        # is what stops signup from creating the account server-side and only then failing to
        # build the instance, which would leave the caller with neither tokens nor a record
        # they knew was created.
        model_fields = getattr(cls, "model_fields", {}) or {}
        payload: dict[str, Any] = {}
        missing: list[str] = []
        for name in cls._signup_fields():
            if name in values:
                payload[name] = values[name]
                continue
            field = model_fields.get(name)
            if field is None:
                payload[name] = None
            elif field.is_required():
                missing.append(name)
            else:
                payload[name] = field.get_default(call_default_factory=True)
        if missing:
            raise ValueError(
                f"{cls.__name__}.{action}() is missing required field"
                f"{'s' if len(missing) > 1 else ''}: {', '.join(missing)}. "
                f"They have no default, so the instance could not be built from the record "
                f"the server would create."
            )
        # The record id SIGNUP creates is the primary key's value (`SET id = $<key>`, #338): a
        # `None` there has the server mint a random id, one no objects().get(<key>) addresses —
        # refused before the exchange as well.
        primary_key = cls.get_index_primary_key()  # type: ignore[attr-defined]
        if primary_key in payload and payload[primary_key] is None:
            raise ValueError(
                f"{cls.__name__}.{action}() requires {primary_key}=: it is the primary key, which SIGNUP makes the record id."
            )
        # #352: a float record id must be an integer that fits an i64. SurrealDB 2.x truncates a fractional one
        # (`SET id = 1.5` creates `<table>:1`, so keys 1.5 and 1.7 collide) and saturates an out-of-range one
        # (`1e19` and `1e20` both become `<table>:9223372036854775807`); 3.x refuses both — refused on both before
        # the exchange. An integral float within range (2.0 → `<table>:2`, on both lines), an int and a bool are left
        # to the server.
        key = payload.get(primary_key) if primary_key is not None else None
        if isinstance(key, float) and not (math.isfinite(key) and key.is_integer() and _I64_MIN <= key < _I64_END):
            raise ValueError(
                f"{cls.__name__}.{action}() got {primary_key}={key!r}: it is the primary key, which SIGNUP makes the "
                f"record id, and a float record id must be an integer in [-2**63, 2**63). Pass an integer or a string."
            )
        return payload

    @classmethod
    async def _authenticate_session(
        cls,
        *,
        action: str,
        payload: dict[str, Any] | None,
        token: str | None,
        bind: bool,
        manager: type[SurrealDBConnectionManager],
        label: str | None = None,
    ) -> tuple[Any, AuthTokens | None]:
        """Run one auth exchange on a throwaway connection and read the record back.

        This is the whole isolation story in one place: the client is built, authenticated,
        queried and closed here, so nothing about the shared connection changes unless the
        caller asked for it with ``bind=True`` — which then adopts the issued tokens, or, for
        ``authenticate``, the caller's token once it resolved to an instance.

        The embedded engine has a single session per database, so there is no throwaway
        connection to run on: ``bind=False`` is refused, and ``bind=True`` runs the exchange on
        the shared session, held exclusively for the whole exchange (:meth:`_authenticate_shared`).

        Args:
            action: the **SDK method** to call (``signup`` / ``signin``), or ``authenticate``.
            manager: the model's connection (v0.29.0), resolved once by the public method: the
                exchange, the shared session it may bind and every check run there.
            label: the **ORM method** to name in error messages, when it differs from *action*.
                :meth:`refresh` rides the SDK's ``signin``, and a caller who asked to refresh
                should not be told that "signin" failed.
        """
        label = label or action
        if manager.is_embedded():
            manager.require_connection()
            if not bind:
                raise SurrealDbError(model_auth_unsupported(cls.__name__, label, manager.get_connection_string()))
            # One exchange at a time on the one shared session, end to end: see _authenticate_shared().
            async with manager._exclusive_embedded_client() as shared:
                if shared is not None:
                    return await cls._authenticate_shared(
                        shared, action=action, payload=payload, token=token, label=label, manager=manager
                    )
            # The URL was re-pointed at a server while this call waited for the engine: serve the
            # configuration as it is now, as get_client() does.
            return await cls._authenticate_session(
                action=action, payload=payload, token=token, bind=bind, manager=manager, label=label
            )
        encoded = _encoding.encode(payload)
        async with manager.ephemeral_client() as client:
            try:
                tokens: AuthTokens | None = None
                if token is not None:
                    await client.authenticate(token)
                else:
                    assert encoded is not None
                    raw = await getattr(client, action)(encoded)
                    access = getattr(raw, "access", None)
                    if not access:
                        raise SurrealDbAuthenticationError(f"The server returned no access token for {label}.")
                    tokens = AuthTokens(access=access, refresh=getattr(raw, "refresh", None))
                record = await client.info()
            except SurrealDbAuthenticationError:
                raise
            except Exception as exc:
                raise wrap_auth_error(exc, label) from exc

        cls._require_record(record, label)

        if bind and tokens is not None:
            # Adopted on the *shared* connection as a second, deliberate round trip: the
            # ephemeral client is already closed and was never the shared one.
            # refresh= because we hold the *matching* pair: without it the shared session
            # would be left unable to renew itself, holding a live rotated token it had
            # silently dropped.
            await manager.authenticate(tokens.access, refresh=tokens.refresh)

        # Bound only when a signup/signin/refresh token was adopted above; authenticate() adopts below.
        user = cls._hydrate_record(record, label, bound=bind and tokens is not None)
        if bind and token is not None:
            # authenticate(): the caller's own token, adopted once it resolved to an instance.
            await manager.authenticate(token)
        return user, tokens

    @classmethod
    async def _authenticate_shared(
        cls,
        client: Any,
        *,
        action: str,
        payload: dict[str, Any] | None,
        token: str | None,
        label: str,
        manager: type[SurrealDBConnectionManager],
    ) -> tuple[Any, AuthTokens | None]:
        """``bind=True`` on the embedded engine: the exchange runs on the shared session itself.

        The caller holds the session exclusively
        (:meth:`SurrealDBConnectionManager._exclusive_embedded_client`), so concurrent ``bind=True``
        calls — any event loop or thread — run one after the other, each reading back the record
        *it* signed in and adopting the token that matches the session; the last one wins. The
        connection-level ``signin``/``signup``/``authenticate``/``invalidate`` hold the same session,
        so they wait for the exchange too, and it for them. Without that, one call's ``info()``
        could read the session another call had just signed in, and the token adopted would not
        be the session's.

        A failed ``bind=True`` must leave the process as it was — what the server path gets for
        free by running the exchange on a throwaway session. So the record is checked **before**
        any token is adopted (for ``authenticate()``, built into the instance too, as on a server),
        and on any failure (cancellation included) the previous session is put back before the
        error propagates: the stored identity, else the in-process owner. An identity set with
        ``store=False`` before the call is not restored: the manager does not know it. One
        exception, as on a server: a ``signup()``/``signin()`` exchange that succeeded adopts its
        token first, so when the record then does not fit the model the session stays signed in as
        that record (the error says so). A ``refresh()`` would too, but cannot succeed on the
        engine: its SurrealQL does not parse ``WITH REFRESH``.
        """
        payload = _encoding.encode(payload)
        tokens: AuthTokens | None = None

        async def exchange() -> Any:
            try:
                if token is not None:
                    return await client.authenticate(token)  # the raw SDK call: nothing stored yet
                return await getattr(client, action)(payload)
            except Exception as exc:
                raise wrap_auth_error(exc, label) from exc

        try:
            # The engine's owner session is tracked around the exchange (v0.50.0, spec §5.7): a failure leaves the
            # session the owner, and the owner user of an in-memory engine is defined first — a refusal of that
            # raises its own SurrealDbConnectionError before the exchange.
            raw = await manager._embedded_exchange(client, exchange)
            try:
                if token is None:
                    access = getattr(raw, "access", None)
                    if not access:
                        raise SurrealDbAuthenticationError(f"The server returned no access token for {label}.")
                    tokens = AuthTokens(access=access, refresh=getattr(raw, "refresh", None))
                record = await client.info()
            except SurrealDbAuthenticationError:
                raise
            except Exception as exc:
                raise wrap_auth_error(exc, label) from exc
            cls._require_record(record, label)
            # authenticate(): as on a server, the caller's token is adopted only once it resolved to an
            # instance, so a record that does not fit the model puts the previous session back too.
            user = cls._hydrate_record(record, label, bound=False) if token is not None else None
        except BaseException:
            await cls._restore_shared_session(client, label, manager)
            raise
        adopted = tokens
        if adopted is None:
            assert token is not None  # the authenticate() path: the caller's token is the session's
            adopted = AuthTokens(access=token, refresh=None)
        manager._adopt_tokens(adopted, store=True, operation=label, client=client, embedded=True)
        if token is not None:
            return user, tokens
        # signup()/signin(): as on a server, a record that does not fit the model leaves the session
        # bound: the exchange itself succeeded, and for a signup the account exists (the error says so).
        return cls._hydrate_record(record, label, bound=True), tokens

    @classmethod
    async def _restore_shared_session(cls, client: Any, label: str, manager: type[SurrealDBConnectionManager]) -> None:
        """Put the embedded engine's shared session back after a failed ``bind=True``.

        The owner, the configured selection and the **stored** token — the identity before the
        call, since nothing was adopted. If that fails too, the slot's selection is stale, so the
        next ``get_client()`` resets again before handing the client out: the caller gets the
        original error, and the process never keeps running as the refused user.

        Runs inside the caller's exclusive hold of the session, so it resets directly: the guard
        is not re-entrant. The reset marks the selection stale before its first await, so a
        cancellation during the restore still leaves the next ``get_client()`` to finish it.
        """
        try:
            await manager._reset_embedded_session(client)
        except Exception as exc:
            # Never the token: only the type of what failed.
            logger.warning(
                "%s.%s() failed and the previous embedded session could not be restored (%s); the next get_client() retries",
                cls.__name__,
                label,
                type(exc).__name__,
            )

    @classmethod
    def _require_record(cls, record: Any, label: str) -> None:
        """Refuse an exchange whose session reports no record: no instance could be built from it."""
        if record is None:
            raise SurrealDbAuthenticationError(
                f"{cls.__name__}.{label}() authenticated successfully but the server returned no "
                f"record, so no instance can be built. The usual cause is table PERMISSIONS: the "
                f"record cannot select itself. Grant it with 'DEFINE TABLE "
                f"{cls.get_table_name()} PERMISSIONS FOR select WHERE id = $auth.id;' "  # type: ignore[attr-defined]
                f"or let define_access() do it (with_table=True, the default)."
            )

    @classmethod
    def _hydrate_record(cls, record: Any, label: str, *, bound: bool) -> Any:
        """Build the model instance from the record the session reports.

        A record that does not fit raises a :class:`SurrealDbError` that names the fields that do
        not fit and Pydantic's error codes (``nickname: missing; prefs: int_parsing``), and quotes
        **nothing from the record** — no value, and no key the model does not declare (listed as
        ``(undeclared field)``): Pydantic's own text does (``input_value=…``, the whole record for a
        missing field; a record key in ``loc``; an unknown discriminator tag or a validator's own
        text in the message), and a user's record carries the password hash. For the same reason
        the validation error is not chained as the cause, so a logged traceback does not print it;
        it stays reachable as ``__context__``.

        :param bound: whether the shared session holds the exchange's new identity when the record
            turns out not to fit: ``signup()``/``signin()``/``refresh()`` with ``bind=True``, whose
            token is adopted first. ``authenticate()`` adopts its token only once the instance is
            built (on the embedded engine, a failure puts the previous session back), and
            ``bind=False`` never touches the shared session: both pass ``False``.
        """
        try:
            return cls.from_db(dict(record))  # type: ignore[attr-defined]
        except Exception as exc:
            # The exchange already succeeded, so on signup the account now exists and a token
            # was issued — both of which a bare pydantic ValidationError would hide. Say so, or
            # the caller retries a signup that will then fail as a duplicate; and say what the
            # shared session holds, since that differs from one path to the other. A refresh
            # spent the token passed in: the server rotated it before the record was read.
            if bound:
                session = "The shared session is now signed in as that record"
                aftermath = {
                    "signup": ", and the record has been created",
                    "refresh": ", the refresh token passed in is spent, and the manager stores the new token pair",
                }.get(label, "")
            else:
                session = "The shared session keeps its previous identity"
                aftermath = {
                    "signup": ", but the record has been created",
                    "refresh": ", but the refresh token passed in is spent and the new token pair is not kept",
                }.get(label, "")
            raise SurrealDbError(
                f"{cls.__name__}.{label}() succeeded but the returned record does not fit the "
                f"model, so no instance could be built ({_misfit_details(exc, cls)}). {session}{aftermath} "
                f"— reconcile the model with the table rather than retrying."
            ) from None

    @classmethod
    async def _exchange(
        cls,
        *,
        action: str,
        payload_kwargs: dict[str, Any],
        bind: bool,
        manager: type[SurrealDBConnectionManager],
        label: str | None = None,
    ) -> "AuthResult[Self]":
        """Build the payload, run the exchange, and pair the instance with its tokens.

        The shared body of :meth:`signup`, :meth:`signin` and :meth:`refresh`, which differ only
        in the credentials they send and the name they answer to. Three copies of these five
        steps had already started to drift; one owner makes the next change a decision instead
        of an omission.
        """
        payload = build_auth_payload(
            access=cls.get_access_name(),
            default_namespace=manager.get_namespace(),
            default_database=manager.get_database(),
            **payload_kwargs,
        )
        user, tokens = await cls._authenticate_session(
            action=action, payload=payload, token=None, bind=bind, manager=manager, label=label
        )
        assert tokens is not None, "a successful exchange always yields tokens"
        return AuthResult(user=user, tokens=tokens)

    @classmethod
    @_cache.invalidates("cls")
    async def signup(cls, *, bind: bool = False, **fields: Any) -> "AuthResult[Self]":
        """Register a new record user, and return the created instance with its tokens.

        ::

            result = await User.signup(email="ada@example.com", password="s3cret", name="Ada")
            result.user     # User instance, with the server-generated id
            result.tokens   # AuthTokens

        Runs on its own short-lived connection: the shared client keeps the identity
        ``set_connection()`` gave it. Pass ``bind=True`` to *also* adopt the new token as the
        process-wide session — convenient in a script or a notebook, wrong in a web application
        serving concurrent users.

        On the embedded engine (``mem://``, ``surrealkv://<path>`` …) there is no own connection
        to run on — one session per database — so ``bind=True`` is required (without it, a
        :class:`SurrealDbError` before any request): the exchange runs on the shared session,
        for every event loop and thread of the process. Concurrent ``bind=True`` calls — and the
        connection-level ``signin()``/``signup()``/``authenticate()``/``invalidate()`` of
        :class:`SurrealDBConnectionManager`, which hold the same session — are **serialised**:
        each one signs in, reads back its own record and adopts its own token before the next
        starts, so the returned instance is always the caller's, the stored token matches the
        session, and the last call wins. The record is checked before
        the token is adopted, and a failure puts the stored identity back (else the in-process
        owner) before raising; an identity set with ``store=False`` is not restored. One
        exception, as on a server: when the exchange succeeded but the record does not fit the
        model, the session stays signed in as that record (the error says so).

        Args:
            bind: adopt the resulting token on the shared connection as well. On the embedded
                engine it is required, and concurrent ``bind=True`` calls (connection-level auth
                calls included) run one at a time: the last one wins.
            **fields: the model's fields. The identifier and password fields are required; the
                rest are optional and reach the server as ``None``.

        Returns:
            An :class:`AuthResult` pairing the hydrated instance with its tokens. The
            instance's password field holds the **hash**, since that is what the server stores.

        Raises:
            TypeError: the model has a field SIGNUP writes that ``Field(exclude=True)`` keeps
                out of ``model_dump()`` (see :meth:`access_ddl`) — before any request, so an
                access defined by hand cannot leave a record that ``update()`` or ``upsert()``
                would strip of its password hash. :meth:`signin`, :meth:`authenticate`,
                :meth:`refresh`, ``update()`` and ``upsert()`` refuse such a model the same way
                (#310), whoever wrote the record.
            ValueError: for an unknown field, a missing required one, or a ``primary_key`` left
                ``None`` (it is the record id SIGNUP creates) — before any request.
            SurrealDbAuthenticationError: if the server refuses the signup, or returns no
                record for the new session (the message says how to grant the permission).
            SurrealDbError: on the embedded engine without ``bind=True``.
        """
        manager: type[SurrealDBConnectionManager] = cls._connection_manager()  # type: ignore[attr-defined]
        manager.require_connection()
        variables = cls._auth_variables("signup", fields, require_all=True)
        return await cls._exchange(action="signup", payload_kwargs={"variables": variables}, bind=bind, manager=manager)

    @classmethod
    async def signin(cls, *, bind: bool = False, **credentials: Any) -> "AuthResult[Self]":
        """Authenticate an existing record user, and return their instance with fresh tokens.

        ::

            result = await User.signin(email="ada@example.com", password="s3cret")

        Only the identifier and password fields are sent — the SIGNIN clause matches on those.
        Isolation and ``bind=`` behave exactly as in :meth:`signup`, on the embedded engine too.

        Raises:
            TypeError: as in :meth:`signup` — before any request.
            ValueError: for an unknown or missing field — before any request.
            SurrealDbAuthenticationError: if the credentials are refused. Both DB lines are
                normalised here: the same wrong password surfaces as ``NotFoundError`` on 3.x
                and ``InternalError`` on 2.6.x.
            SurrealDbError: on the embedded engine without ``bind=True``.
        """
        manager: type[SurrealDBConnectionManager] = cls._connection_manager()  # type: ignore[attr-defined]
        manager.require_connection()
        variables = cls._auth_variables("signin", credentials, require_all=False)
        return await cls._exchange(action="signin", payload_kwargs={"variables": variables}, bind=bind, manager=manager)

    @classmethod
    async def authenticate(cls, token: str, *, bind: bool = False) -> "Self":
        """Resolve a stored JWT to the model instance it belongs to.

        The per-request half of a web login: the browser sends back the token :meth:`signin`
        issued, and this turns it into the current user::

            me = await User.authenticate(request.headers["authorization"])

        Runs on its own connection, so concurrent requests for different users never share an
        identity. Returns the instance directly — there are no new tokens to hand back, since
        the caller already holds the one they passed in. ``bind=`` behaves as in :meth:`signup`,
        on the embedded engine too.

        Raises:
            TypeError: as in :meth:`signup` (#310) — before any request: the instance returned
                would be one ``update()`` and ``upsert()`` strip of its password hash.
            SurrealDbAuthenticationError: if the token is malformed, expired or revoked. A
                malformed one is rejected by the SDK's own schema check without ever reaching
                the server, and is normalised here like any other auth failure.
            SurrealDbError: on the embedded engine without ``bind=True``.
        """
        cls._refuse_signup_fields_excluded()
        # On a server, bind=True adopts the token on the shared connection once it resolved to an
        # instance; on the embedded engine the exchange runs on the shared session and adopts the
        # token itself — one SDK authenticate(), not a second one through the manager.
        manager: type[SurrealDBConnectionManager] = cls._connection_manager()  # type: ignore[attr-defined]
        user, _ = await cls._authenticate_session(action="authenticate", payload=None, token=token, bind=bind, manager=manager)
        return user  # type: ignore[no-any-return]

    @classmethod
    async def refresh(cls, refresh_token: str, *, bind: bool = False) -> "AuthResult[Self]":
        """Renew a session from a refresh token — **SurrealDB 3.x only**.

        Requires the model to be configured with ``with_refresh=True`` and its access method
        defined on a 3.x server; 2.6.x cannot parse ``WITH REFRESH`` at all, so no refresh
        token ever exists there and this call fails.

        .. warning::
            **Refresh tokens rotate.** A successful exchange kills the token it spent,
            immediately and permanently. Persist ``result.tokens.refresh`` before the next
            request: dropping it logs the user out for good, with nothing raised here to warn
            you.

        Raises:
            TypeError: as in :meth:`signup` (#310) — before any request, so the refresh token is
                not spent: the instance returned would be one ``update()`` and ``upsert()`` strip
                of its password hash.
            ValueError: if no connection is configured, or the model is not declared with
                ``with_refresh=True`` — both before any request.
            SurrealDbAuthenticationError: if the token is spent or expired, or the server does
                not support refresh.
            SurrealDbError: on the embedded engine without ``bind=True`` (``bind=`` behaves as
                in :meth:`signup`); or when the exchange succeeded but the record does not fit
                the model. The token passed in is then spent all the same: without ``bind`` the
                new pair is not kept either (sign in again), with ``bind=True`` the manager stores
                it (:meth:`SurrealDBConnectionManager.get_refresh_token`) and the shared session
                is signed in as that record. The error says which.
        """
        cls._refuse_signup_fields_excluded()
        manager: type[SurrealDBConnectionManager] = cls._connection_manager()  # type: ignore[attr-defined]
        manager.require_connection()
        if not cls._auth_setting("with_refresh", False):
            # Without this the exchange reaches the server and comes back "No record was
            # returned" — indistinguishable from a wrong password, for what is actually a
            # model misconfiguration.
            raise ValueError(
                f"{cls.__name__} is not configured for refresh tokens. Set "
                f"with_refresh=True in its model_config (SurrealDB 3.x only) and re-run "
                f"define_access() before calling refresh()."
            )
        # The SDK renews through signin(); only the wording should say "refresh".
        return await cls._exchange(
            action="signin", payload_kwargs={"refresh": refresh_token}, bind=bind, manager=manager, label="refresh"
        )

    @classmethod
    async def refresh_access_token(cls, refresh_token: str) -> "AuthResult[Self]":
        """Exchange a refresh token for a new access token and a new refresh token — **SurrealDB 3.x only**.

        The full SurrealDB-ORM's name for :meth:`refresh` (v0.51.0)::

            result = await User.refresh_access_token(stored_refresh_token)
            result.token, result.refresh_token   # the new pair: persist the refresh token

        It is exactly ``refresh(refresh_token)``: the exchange runs on a short-lived connection of its
        own, and the shared connection's identity is unchanged (``bind=`` stays available on
        :meth:`refresh` only). The refresh token passed in is spent.

        Raises:
            TypeError, ValueError, SurrealDbAuthenticationError, SurrealDbError: as :meth:`refresh`, in
                the same cases (SurrealDB 2.x has no refresh tokens: the call fails as there).
        """
        return await cls.refresh(refresh_token)
