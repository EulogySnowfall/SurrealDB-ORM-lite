import ast
import contextlib
import copy
import dataclasses
import functools
import logging
import sys
import types
import typing
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from types import UnionType
from typing import TYPE_CHECKING, Any, Literal, Self, TypeVar, overload

import pydantic
from pydantic import BaseModel, ConfigDict, ModelWrapValidatorHandler, PrivateAttr, TypeAdapter, model_validator
from pydantic_core import PydanticUndefined, ValidationError

from . import _client, _sdk_values, _sub_keys
from . import cache as _cache
from . import encoding as _encoding
from . import geo as _geo
from . import time_travel as _time_travel
from ._sdk import NotFoundError, RecordID, SdkDuration, ServerError
from .connection_manager import SurrealDBConnectionManager
from .define_parser import parse_define_table
from .exceptions import SurrealDbError
from .functions import SurrealFunc, _ComputedDefault
from .model_ddl import Column, field_statement, field_statement_keeping, model_columns
from .routing import check_config_connection, check_same_connection, check_transaction
from .schema import (
    Event,
    TableClauses,
    changefeed_text,
    check_events_config,
    check_relation_config,
    check_table_config,
    check_view_config,
    check_view_query,
    comment_text,
    dependent_views,
    dependents_not_removed,
    ensure_async_events_supported,
    ensure_view_query_supported,
    ensure_view_removable,
    event_subject,
    permissions_rules,
    read_table_definitions,
    read_table_fields,
    remove_event_statement,
    remove_view_statement,
    table_holds_records,
    table_kind,
    table_permissions_text,
    table_refused,
    table_statement,
    table_statement_keeping,
    user_extra_refused,
    view_statement,
    view_statement_keeping,
    view_table_refused,
    view_write_refused,
)
from .schema_state import FieldState, TableState
from .search import (
    Index,
    analyzers_after_removals,
    apply_analyzers,
    apply_rebuilds,
    check_analyzers_redefined_in,
    check_indexes_config,
    check_named_analyzers,
    checked_overwrite,
    declared_analyzers,
    fulltext_keyword,
    index_subject,
    indexes_using,
    model_index_statements,
    plan_analyzers,
    plan_indexes,
    read_database_info,
    read_table_indexes,
    remove_index_statement,
    stored_indexes_using,
    transaction_analyzer_refused,
    transaction_write_refused,
    warn_redefined,
)
from .signals import (
    around_delete,
    around_save,
    around_update,
    post_delete,
    post_save,
    post_update,
    pre_delete,
    pre_save,
    pre_update,
)
from .transaction import BufferedTransaction, Transaction
from .types import Duration, SchemaMode, TableType, _duration_from_sdk, _timedelta_from_sdk
from .utils import (
    PLAIN_CONTENT,
    VALID_ALIAS_PATTERN,
    apply_ddl_statements,
    build_set_clause,
    coerce_endpoint,
    edge_write_error,
    format_record_id,
    merge_extra_vars,
    replace_content,
    rich_filter_type,
    rich_write_type,
    statement_rows,
    user_namespace,
    validate_alias_name,
    validate_edge_name,
    validate_field_name,
    validate_graph_path,
    validate_patch_operations,
    validate_thing,
)
from .vector import declared_vectors

if TYPE_CHECKING:
    from .edge import BaseSurrealEdge
    from .model_auth import AuthenticatedUserMixin

logger = logging.getLogger(__name__)

_E = TypeVar("_E", bound="BaseSurrealEdge")
_V = TypeVar("_V")

# Per-class derivations of v0.18.0, computed once on first use. They cannot be built in
# ``__init_subclass__``: that runs inside ``type.__new__``, before Pydantic has finished
# assembling ``model_fields``, so the aliases would not be visible yet. Keyed on the class
# object, which is what makes them inheritance-correct — a subclass gets its own entry.
_ALIAS_MAPS: dict[type, tuple[dict[str, str], dict[str, str]]] = {}
_SERVER_FIELDS: dict[type, frozenset[str]] = {}
# The read kinds of v0.23.0 (``BaseSurrealModel._read_kinds``), filled once Pydantic completed the class.
_READ_KINDS: dict[type, dict[str, str]] = {}
# The rich fields a str filter value is read as (#220, ``BaseSurrealModel._filter_types``), by column.
_FILTER_TYPES: dict[type, dict[str, tuple[str, type]]] = {}
# The rich fields a str keyword write is validated as (#221, ``BaseSurrealModel._write_types``), by Python name.
_WRITE_TYPES: dict[type, dict[str, tuple[str, TypeAdapter[Any]]]] = {}
# The fields a write sync validates (#228): their annotations (``BaseSurrealModel._sync_fields``) and
# the adapters built from them on first use, ``None`` for one that cannot be built (``_sync_adapter``).
_SYNC_FIELDS: dict[type, dict[str, Any]] = {}
_SYNC_ADAPTERS: dict[type, dict[str, TypeAdapter[Any] | None]] = {}
# The fields the model's own validators may reshape (``BaseSurrealModel._sync_reshaped``), where a
# field validated alone would differ from a read (#228).
_SYNC_RESHAPED: dict[type, frozenset[str]] = {}
# ``_sync_reshaped()`` of a model whose own validators may reshape every field.
_ALL_FIELDS: frozenset[str] = frozenset({"*"})
# The key under which a node of ``_with_sdk_timedeltas``'s trie holds the value that replaces it (#228).
_LEAF = object()
# Whether validating a model may run code of the user's on its input (``BaseSurrealModel._runs_input_code``, #228).
_INPUT_CODE: dict[type, bool] = {}
# Whether validating a model may refuse the SDK's ``Duration`` where ``set_data`` does not convert it
# (``BaseSurrealModel._may_refuse_sdk_durations``, #228).
_MAY_REFUSE_DURATIONS: dict[type, bool] = {}
# The core schema types of a validator function, which may receive the input itself (``_schema_runs_input_code``).
_INPUT_FUNCTIONS = frozenset({"function-before", "function-after", "function-wrap", "function-plain"})

# ``tuple`` and ``Annotated`` subscripted with annotations known at run time (mypy takes them for types).
_TUPLE: Any = tuple
_ANNOTATED: Any = typing.Annotated


@functools.cache
def _auth_mixin() -> "type[AuthenticatedUserMixin]":
    """``model_auth.AuthenticatedUserMixin``, imported on first use — ``model_auth`` sits above this module — and kept,
    so that the SG1 check of the full replaces ``update()`` and ``upsert()`` (#310) costs a call and an
    ``issubclass()`` on every model."""
    from .model_auth import AuthenticatedUserMixin

    return AuthenticatedUserMixin


def _refuse_legacy_table_name(cls: type) -> None:
    """Refuse the removed ``_table_name: ClassVar[str]`` of ``cls`` or of a base, a plain mixin included (#421).

    Deprecated since v0.22.0 for ``model_config = SurrealConfigDict(table_name=…)``. Only the ``ClassVar`` form is a
    plain ``str`` on the class, and it is the only form that ever named a table. ``_table_name = "t"`` and
    ``_table_name: str = "t"`` are Pydantic **private attributes** — the class answers a ``ModelPrivateAttr`` — and
    never named one: they are left alone.

    Raises:
        TypeError: the class carries the ``ClassVar``; the message names the key that replaces it.
    """
    legacy = getattr(cls, "_table_name", None)
    if isinstance(legacy, str):
        raise TypeError(
            f"{cls.__name__}._table_name was removed (deprecated since v0.22.0): it no longer names the table. "
            f"Use model_config = SurrealConfigDict(table_name={legacy!r})."
        )


def _check_table_name(cls: type, key: str, name: Any) -> None:
    """Refuse a table name that is not a SurrealQL identifier: it is interpolated into queries.

    Raises:
        TypeError: ``name`` is not a ``str``.
        ValueError: ``name`` is not an identifier (letters, digits, underscores; not starting
            with a digit). ``fullmatch`` so a trailing newline does not slip through ``$``.
    """
    if not isinstance(name, str):
        raise TypeError(f"{cls.__name__}: {key} must be a str, got {type(name).__name__}.")
    if not VALID_ALIAS_PATTERN.fullmatch(name):
        raise ValueError(
            f"{cls.__name__}: {key} {name!r} must be an identifier (letters, digits, underscores; "
            "not starting with a digit): it is interpolated into SurrealQL."
        )


def _read_kind(annotation: Any) -> str | None:
    """Return the read kind of a field annotation: ``"timedelta"``, ``"duration"``, ``"geometry"`` or ``None``.

    A geometry field (v0.24.0) — ``GeoField[...]``, an alias such as ``PointField``, an ORM
    geometry class or a union of them, with or without ``None`` — is ``"geometry"``. It is checked
    first, so ``GeoField["point|polygon"]`` has a kind too; ``list[GeometryPoint]``,
    ``GeometryPoint | str`` and the SDK's classes have none.

    Otherwise (v0.23.0) unwraps ``Annotated``, then a union of exactly one non-``None`` member with
    ``None``, then ``Annotated`` again. Only exactly ``timedelta`` or exactly the ORM's ``Duration``
    has a kind: ``timedelta | str``, ``list[timedelta]``, a ``timedelta`` subclass or
    ``Range[timedelta]`` has none.
    """
    if _geo._geo_kinds(annotation) is not None:
        return "geometry"
    if typing.get_origin(annotation) is typing.Annotated:
        annotation = typing.get_args(annotation)[0]
    if typing.get_origin(annotation) in (typing.Union, UnionType):
        members = typing.get_args(annotation)
        if len(members) != 2 or type(None) not in members:
            return None
        annotation = members[0] if members[1] is type(None) else members[1]
        if typing.get_origin(annotation) is typing.Annotated:
            annotation = typing.get_args(annotation)[0]
    if annotation is timedelta:
        return "timedelta"
    if annotation is Duration:
        return "duration"
    return None


def _is_input(node: Any, value: Any, copies: Mapping[int, Any] | None) -> bool:
    """Whether ``node``, found in the data, is ``value``, the input of an error, or the SDK ``Duration`` whose copy it is (#228).

    ``copies`` is the ``memo`` of the deep copy a first run validated instead of the data
    (:func:`_validated_with_sdk_timedeltas`), which maps the ``id`` of each copied object to its copy.
    """
    if node is value:
        return True
    return copies is not None and type(node) is SdkDuration and copies.get(id(node)) is value


def _path_to(
    data: Any, loc: Sequence[int | str], value: Any, copies: Mapping[int, Any] | None = None
) -> list[int | str] | None:
    """The keys and indexes that lead from ``data`` to ``value`` along an error's ``loc``, or ``None`` (#228).

    ``loc`` names ``dict`` keys and ``list`` or ``tuple`` indexes, mixed with the tags Pydantic
    adds for a union member (``"RfSub"``, ``"timedelta"``…), which name nothing in the data: a
    ``str`` that is not a key of the current ``dict``, or that meets a ``list`` or ``tuple``, is
    skipped, and so is the rest of ``loc`` once ``value`` itself is reached. Only plain ``dict``,
    ``list`` and ``tuple`` containers are entered. A path is returned only when it ends on
    ``value`` itself (identity), so a tag that happens to be a key never leads to another value.
    When the error comes from a deep copy of ``data`` (``copies``, see :func:`_is_input`), the
    path must end on the SDK ``Duration`` of ``data`` whose copy ``value`` is.
    """
    path: list[int | str] = []
    node = data
    for part in loc:
        if _is_input(node, value, copies):
            break
        container = type(node)
        key = container is dict and part in node
        index = container in (list, tuple) and type(part) is int and 0 <= part < len(node)
        if key or index:
            node = node[part]
        elif type(part) is str and container in (dict, list, tuple):
            continue
        else:
            return None
        path.append(part)
    return path if _is_input(node, value, copies) else None


def _copy_with(node: Any, items: Mapping[int | str, Any]) -> Any:
    """A copy of the container ``node`` with ``items`` set in it, of the same type: ``dict``, ``list`` or ``tuple`` (#228).

    The only place :func:`_rebuilt` copies a container, once per container on a converted path;
    ``node`` itself is never mutated, and its other items are kept by identity.
    """
    if type(node) is dict:
        return {**node, **items}
    copied = list(node)
    for index, value in items.items():
        copied[typing.cast(int, index)] = value
    return copied if type(node) is list else tuple(copied)


def _rebuilt(node: Any, trie: Mapping[Any, Any]) -> Any:
    """``node`` with the values the ``trie`` of :func:`_with_sdk_timedeltas` names replaced, in one pass (#228).

    A ``trie`` node maps a key or index of ``node`` to the ``trie`` of the item found there, or
    holds the new value under ``_LEAF`` when ``node`` itself is replaced. The paths come from
    :func:`_path_to`, so they enter only plain ``dict``, ``list`` and ``tuple`` containers: each
    one on a path is copied once (:func:`_copy_with`), and every item off the paths is kept by
    identity.
    """
    if _LEAF in trie:
        return trie[_LEAF]
    return _copy_with(node, {part: _rebuilt(node[part], child) for part, child in trie.items()})


def _with_sdk_timedeltas(data: Any, error: ValidationError, copies: Mapping[int, Any] | None = None) -> Any:
    """``data`` with the SDK's ``Duration`` values a ``timedelta`` refused converted, or ``None`` when there is none (#228).

    Pydantic's ``timedelta`` refuses the SDK's ``Duration`` (``time_delta_type``), the value every
    read returns for a SurrealDB ``duration``. For each such error whose input is exactly the SDK's
    class, the input found in ``data`` at the error's ``loc`` (:func:`_path_to`) is replaced by
    ``_timedelta_from_sdk(input)``, floored to the microsecond. The paths are gathered first, then
    ``data`` is rebuilt in one pass (:func:`_rebuilt`): each container on a path is copied once,
    whatever the number of values below it, and ``data`` itself is never mutated. Two errors that
    lead to one position (a union of models with the same field) convert it once. An input that
    rule leaves alone (negative, beyond ``timedelta.max``) and an input the ``loc`` does not lead
    to (a ``mode="before"`` validator rebuilt the data…) are not converted. ``copies``: the error
    comes from a deep copy of ``data`` (see :func:`_path_to`). Never raises.
    """
    try:
        trie: dict[Any, Any] = {}
        for detail in error.errors(include_url=False, include_context=False):
            value = detail.get("input")
            if detail["type"] != "time_delta_type" or type(value) is not SdkDuration:
                continue
            converted = _timedelta_from_sdk(value)
            path = None if converted is value else _path_to(data, detail["loc"], value, copies)
            if path is None:
                continue
            node = trie
            for part in path:
                node = node.setdefault(part, {})
            node.setdefault(_LEAF, converted)
        return _rebuilt(data, trie) if trie else None
    except Exception:
        return None


def _validated_with_sdk_timedeltas(validate: Callable[[Any], _V], data: Any, isolate: bool = False) -> _V:
    """``validate(data)``, run once more with the SDK's durations converted when a ``timedelta`` refused them (#228).

    A ``timedelta`` below the top level of a model (a sub-model's field, ``list[timedelta]``,
    ``timedelta | str``…) then reads the SDK's ``Duration`` as a top-level one does
    (:meth:`BaseSurrealModel.set_data`), floored to the microsecond. Without such a value
    (:func:`_with_sdk_timedeltas`), the error of ``validate(data)`` is raised; otherwise the second
    run gives the result, so an error then names what is really wrong with the data. ``data``
    itself is never mutated by the conversion.

    The second run never starts from input the first one may have changed. ``isolate`` says that
    ``validate`` may run code of the user's on its input (:func:`_schema_runs_input_code`), which
    may change ``data`` in place: a ``mode="before"`` validator that reads stored cents as a price,
    or an ``after`` validator or ``model_post_init`` that appends to a list Pydantic passed through
    (``Any``), would then be applied twice. The first run then validates a deep copy of ``data``,
    and the second starts again from ``data``, untouched, converting there only the SDK
    ``Duration`` whose copy the first run refused (:func:`_path_to`), so that code is applied once
    to the result. A value that code moved is not found, and stays refused. Nothing is copied when
    ``data`` holds no SDK ``Duration`` (:func:`_holds_sdk_duration`), since there is nothing to
    convert; when ``data`` cannot be copied, there is no second run, and the error of the first is
    raised, as without the conversion. The accepted residual: on a model with such a ``timedelta``
    and with code of the user's, a first run that succeeds builds the instance from the copy, so
    objects the caller passed are held as copies when the input also holds the SDK's own
    ``Duration`` (reads are unaffected, since the row is the SDK's).
    """
    copies: dict[int, Any] | None = None
    first = data
    if isolate:
        if not _holds_sdk_duration(data):
            return validate(data)
        copies = {}
        try:
            first = copy.deepcopy(data, copies)
        except Exception:
            return validate(data)
    try:
        return validate(first)
    except ValidationError as exc:
        fixed = _with_sdk_timedeltas(data, exc, copies)
        if fixed is None:
            raise
    return validate(fixed)


def _holds_sdk_duration(data: Any) -> bool:
    """Whether ``data`` is the SDK's ``Duration`` or holds one in its plain ``dict``, ``list`` and ``tuple`` containers (#228).

    At any depth: the places :func:`_with_sdk_timedeltas` can convert one (:func:`_path_to`). The
    walk does not recurse and enters each container once, so a deep or self-referencing value
    cannot exhaust it.
    """
    stack: list[Any] = [data]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind is SdkDuration:
            return True
        if (kind is dict or kind is list or kind is tuple) and id(node) not in seen:
            seen.add(id(node))
            stack.extend(node.values() if kind is dict else node)
    return False


def _schema_runs_input_code(schema: Any) -> bool:
    """Whether a Pydantic core schema may run code of the user's on its input, at any depth (#228).

    Every hook that runs code of the user's during validation counts, because a value Pydantic
    passes through (``Any``, ``object``, an arbitrary class) is the input object itself, so even
    code that runs after its field validated receives it. That is a validator function of any mode
    (``before``, ``after``, ``wrap``, ``plain``: a model or field validator, a ``BeforeValidator``
    or ``AfterValidator`` in ``Annotated``, a custom type's validator…), a model with its own
    ``__init__`` or ``model_post_init``, a dataclass with a ``__post_init__``, a callable
    ``Discriminator`` and a ``default_factory`` that takes the validated data (see
    :func:`_node_runs_input_code`). Such code may change a ``dict`` or ``list`` of the input in
    place, which a second validation of that input would apply twice (see
    :func:`_validated_with_sdk_timedeltas`). Every node of the schema is walked, nested models and
    definitions included, except serializers (a ``serialization`` schema), which never see the
    input. The ORM's and Pydantic's own functions do not count (:func:`_is_library_callable`):
    Pydantic's ``model_post_init`` of a model with private attributes, for one. Anything
    unexpected, a schema that is not a ``dict`` included, gives ``True``, the safe answer. Never
    raises.
    """
    if not isinstance(schema, dict):
        return True
    try:
        stack: list[Any] = [schema]
        seen: set[int] = set()
        while stack:
            node = stack.pop()
            if not isinstance(node, dict | list | tuple) or id(node) in seen:
                continue
            seen.add(id(node))
            if not isinstance(node, dict):
                stack.extend(node)
                continue
            if _node_runs_input_code(node):
                return True
            stack.extend(value for key, value in node.items() if key != "serialization")
        return False
    except Exception:
        return True


def _node_runs_input_code(node: dict[str, Any]) -> bool:
    """Whether one node of a core schema runs code of the user's during validation (see :func:`_schema_runs_input_code`).

    A validator function (``function-before``, ``-after``, ``-wrap`` or ``-plain``) that is not
    library code; a ``model`` with its own ``__init__`` (``custom_init``) or whose ``post_init``
    hook is not library code; a ``dataclass`` whose ``__post_init__`` is not library code; a
    ``tagged-union`` whose discriminator is a callable that is not library code; a ``default`` whose
    ``default_factory`` takes the validated data and is not library code. May raise on an
    unexpected node, which the caller counts as ``True``.
    """
    kind = node.get("type")
    if kind in _INPUT_FUNCTIONS:
        function = node.get("function")
        return not isinstance(function, dict) or not _is_library_callable(function.get("function"))
    if kind == "model":
        post_init = node.get("post_init")
        return bool(node.get("custom_init")) or (
            post_init is not None and not _is_library_callable(getattr(node["cls"], post_init))
        )
    if kind == "dataclass":
        return bool(node.get("post_init")) and not _is_library_callable(node["cls"].__post_init__)
    if kind == "tagged-union":
        discriminator = node.get("discriminator")
        return callable(discriminator) and not _is_library_callable(discriminator)
    if kind == "default":
        return bool(node.get("default_factory_takes_data")) and not _is_library_callable(node.get("default_factory"))
    return False


def _schema_refuses_sdk_durations(schema: Any, cls: type, top_level: Collection[str]) -> bool:
    """Whether validating ``cls`` may refuse the SDK's ``Duration`` where ``set_data`` does not convert it (#228).

    ``schema`` is the core schema of ``cls`` and ``top_level`` the names of its fields that
    :meth:`BaseSurrealModel.set_data` converts (read kind ``timedelta``). Pydantic refuses the SDK's
    ``Duration`` at a ``timedelta`` node, so the answer is whether the schema holds one anywhere
    except as the direct schema of such a field of ``cls`` (in its own ``model-fields``), reached
    from the field only through ``default`` and ``nullable`` wrappers: ``ttl: timedelta | None`` does
    not count, ``timedelta | str``, ``list[timedelta]``, ``Annotated[timedelta, AfterValidator(…)]``
    and a ``timedelta`` in a sub-model, a dataclass or a ``TypedDict`` do. The ORM's ``Duration``
    and ``Range`` hold no ``timedelta`` node. Every node is walked, nested models and definitions
    included, except serializers (a ``serialization`` schema), which never validate. Anything
    unexpected, a schema that is not a ``dict`` included, gives ``True``, the safe answer. Never
    raises.
    """
    if not isinstance(schema, dict):
        return True
    try:
        allowed: set[int] = set()
        stack: list[Any] = [schema]
        seen: set[int] = set()
        while stack:
            node = stack.pop()
            if not isinstance(node, dict | list | tuple):
                continue
            if isinstance(node, dict) and node.get("type") == "timedelta":
                if id(node) not in allowed:
                    return True
                allowed.discard(id(node))  # one field holds it: met again elsewhere, it counts
                continue
            if id(node) in seen:
                continue
            seen.add(id(node))
            if not isinstance(node, dict):
                stack.extend(node)
                continue
            if node.get("type") == "model" and node.get("cls") is cls:
                allowed |= _top_level_timedelta_nodes(node, top_level)
            stack.extend(value for key, value in node.items() if key != "serialization")
        return False
    except Exception:
        return True


def _top_level_timedelta_nodes(model: Mapping[str, Any], top_level: Collection[str]) -> set[int]:
    """The ``id`` of each ``timedelta`` node that is the direct schema of a field in ``top_level`` (#228).

    ``model`` is the ``model`` node of the class. Its ``model-fields`` sit below the class's own
    ``mode="before"`` validators (``set_data`` among them) and v1 root validators; each field's
    schema is followed through ``default`` and ``nullable`` wrappers only. A field whose schema
    leads anywhere else gives nothing, so its ``timedelta`` node counts
    (:func:`_schema_refuses_sdk_durations`). May raise on an unexpected node, which the caller
    counts as ``True``.
    """
    fields = model["schema"]
    while fields.get("type") in ("function-before", "function-after"):
        fields = fields["schema"]
    if fields.get("type") != "model-fields":
        return set()
    found: set[int] = set()
    for name, field in fields["fields"].items():
        if name not in top_level:
            continue
        node = field["schema"]
        while node.get("type") in ("default", "nullable"):
            node = node["schema"]
        if node.get("type") == "timedelta":
            found.add(id(node))
    return found


def _is_library_callable(func: Any) -> bool:
    """Whether a validator or ``model_post_init`` comes from the ORM, the SDK or Pydantic rather than the user's code.

    The SDK's own validator is its ``RecordID``'s. Read from the module of the function (a
    ``classmethod`` validator is bound: its ``__func__``;
    a ``functools.partial``: the function it wraps). Pydantic's wrapper of a user
    ``model_post_init`` copies the user's module (``functools.wraps``), so it counts as the user's.
    A callable without a module counts as the user's too. Used by
    :meth:`BaseSurrealModel._sync_reshaped` and :func:`_schema_runs_input_code` (#228).
    """
    while isinstance(func, functools.partial):
        func = func.func
    module = getattr(getattr(func, "__func__", func), "__module__", None)
    return isinstance(module, str) and module.partition(".")[0] in ("surreal_orm_lite", "surrealdb", "pydantic")


def _own_annotation_names(cls: type) -> set[str]:
    """Return the names annotated in **this** class's body, ignoring inherited ones.

    Python 3.14 (PEP 649) evaluates annotations lazily, so they are no longer stored in
    ``cls.__dict__["__annotations__"]`` by the time ``__init_subclass__`` runs — only an
    ``__annotate_func__`` is. Reading the old location there silently yields ``{}``, which
    would quietly disable any logic built on it. ``annotationlib`` is the supported accessor;
    its ``STRING`` format returns the annotations unevaluated, so a forward reference can't
    raise here.
    """
    try:
        import annotationlib  # type: ignore[import-not-found]
    except ImportError:  # Python < 3.14
        return set(cls.__dict__.get("__annotations__", {}))
    return set(annotationlib.get_annotations(cls, format=annotationlib.Format.STRING))


#: A name the completion's memory looked up and found unbound (issue #345): never a value a namespace holds.
_UNBOUND: typing.Final = object()

#: One remembered binding of ``_complete_pending_checks()`` (issues #345, #395): ``(label, value)``, the label naming
#: where the value was read (``"module"``, a dependency, or a name in a namespace), the value kept and compared by
#: identity.
_Binding = tuple[str, object]


def _raw_annotations(cls: type) -> dict[str, Any]:
    """The annotations written in *cls*'s own body, unevaluated: strings and ``ForwardRef`` left as they are.

    Python 3.14 (PEP 649) keeps them behind ``__annotate__``; ``annotationlib``'s ``STRING`` format returns them as
    text without evaluating them, so an undefined name cannot raise here (see ``_own_annotation_names()``).
    """
    try:
        import annotationlib  # type: ignore[import-not-found]
    except ImportError:  # Python < 3.14
        return dict(cls.__dict__.get("__annotations__", {}))
    try:
        return dict(annotationlib.get_annotations(cls, format=annotationlib.Format.STRING))
    except Exception:  # an ``__annotate__`` of the user's own that raises: nothing to read
        return {}


def _forward_texts(annotation: Any, texts: list[str]) -> None:
    """Append to *texts* the forward references *annotation* holds: itself when it is a string, the text of a
    ``ForwardRef``, and those of its arguments (``list["B"]``, ``Annotated["B", …]``) in turn. The values of a
    ``Literal`` and the metadata of an ``Annotated`` are not annotations: never read as forward references."""
    if isinstance(annotation, str):
        texts.append(annotation)
    elif isinstance(annotation, typing.ForwardRef):
        texts.append(annotation.__forward_arg__)
    else:
        origin = typing.get_origin(annotation)
        if origin is Literal:
            return
        arguments = typing.get_args(annotation)
        for argument in arguments[:1] if origin is typing.Annotated else arguments:
            _forward_texts(argument, texts)


def _subscripted_name(node: ast.expr) -> str:
    """The last name of the expression a subscript reads from: ``"Literal"`` for ``Literal[…]`` and
    ``typing.Literal[…]``, ``""`` for anything else than a name or an attribute."""
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


@functools.lru_cache(maxsize=1024)
def _mentioned_names(text: str) -> tuple[str, ...]:
    """The names the forward reference *text* mentions, dotted for an attribute of a name (``"mod.B"``), each once, in
    the order met; the texts of its string constants (``"list['B']"``) read in turn. The values of a ``Literal[…]``
    and the metadata of an ``Annotated[…]`` (all its arguments but the first) are values, not annotations: their names
    count (``Literal[Color.RED]``, ``Field(ge=LIMIT)``: Pydantic evaluates them), their strings are never read as
    forward references (``Literal['user']``, ``Field(description='admin')``). ``()`` for a text that is not an
    expression: Pydantic cannot evaluate it either."""
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except (SyntaxError, ValueError):
        return ()
    found: dict[str, None] = {}
    nodes: list[tuple[ast.AST, bool]] = [(tree.body, False)]  # each node, and whether it is part of a value
    while nodes:
        node, in_value = nodes.pop(0)
        if isinstance(node, ast.Name):
            found[node.id] = None
        elif isinstance(node, ast.Attribute):
            parts: list[str] = []
            current: ast.expr = node
            while isinstance(current, ast.Attribute):
                parts.append(current.attr)
                current = current.value
            if isinstance(current, ast.Name):
                found[".".join([current.id, *reversed(parts)])] = None
            else:  # ``f().x``: the names of the expression the attribute is read from
                nodes.append((current, in_value))
        elif not in_value and isinstance(node, ast.Subscript) and _subscripted_name(node.value) in ("Literal", "Annotated"):
            nodes.append((node.value, False))
            arguments = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
            if _subscripted_name(node.value) == "Annotated" and arguments:
                nodes.append((arguments[0], False))
                arguments = arguments[1:]
            nodes.extend((argument, True) for argument in arguments)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if not in_value:
                for name in _mentioned_names(node.value):
                    found[name] = None
        else:
            nodes.extend((child, in_value) for child in ast.iter_child_nodes(node))
    return tuple(found)


def _lookup(namespace: Mapping[str, Any], name: str) -> object:
    """The value *name* (dotted: ``"mod.B"``) has in *namespace*, ``_UNBOUND`` when it has none. An attribute is read
    from the ``__dict__`` of a module or a class only, never through ``getattr()``: no user code runs here."""
    root, *attributes = name.split(".")
    value: object = namespace.get(root, _UNBOUND)
    for attribute in attributes:
        if not isinstance(value, type | types.ModuleType):
            break
        value = vars(value).get(attribute, _UNBOUND)
    return value


def _bindings(
    namespaces: Sequence[Mapping[str, Any]], annotations: Iterable[Any], label: str
) -> tuple[list[_Binding], list[object]]:
    """What ``_complete_pending_checks()`` remembers of *namespaces* (issue #395): the value of each name the forward
    references of *annotations* mention, in each namespace, ``_UNBOUND`` when it has none — and, a value being itself
    a forward reference (``Later = "Missing"``), the names that one mentions in turn. Never a whole namespace: a name
    no annotation mentions can change without a new ``model_rebuild()``. Returns those bindings and the values found,
    for ``_incomplete_dependencies()`` to walk."""
    texts: list[str] = []
    for annotation in annotations:
        _forward_texts(annotation, texts)
    pending = [name for text in texts for name in _mentioned_names(text)]
    seen: set[str] = set()
    found: list[_Binding] = []
    values: list[object] = []
    while pending:
        name = pending.pop(0)
        if name in seen:
            continue
        seen.add(name)
        for index, namespace in enumerate(namespaces):
            value = _lookup(namespace, name)
            found.append((f"{label}{index}:{name}", value))
            if value is not _UNBOUND:
                values.append(value)
                more: list[str] = []
                _forward_texts(value, more)
                pending.extend(name for text in more for name in _mentioned_names(text))
    return found, values


def _field_annotations(model: type[BaseModel]) -> list[Any]:
    """The annotation each field of *model* was declared with, unevaluated, read from the first class of its MRO that
    declares it (an inherited field from its parent's body)."""
    declared: dict[type, dict[str, Any]] = {}
    annotations: list[Any] = []
    for name in model.model_fields:
        for cls in model.__mro__:
            if cls not in declared:
                declared[cls] = _raw_annotations(cls)
            if name in declared[cls]:
                annotations.append(declared[cls][name])
                break
    return annotations


def _return_annotation(func: object) -> object:
    """The ``return`` annotation of the function *func*, unevaluated (``annotationlib``'s ``STRING`` format on Python
    3.14+, its ``__annotations__`` before); ``None`` when it has none or is not a plain function (a property's
    ``fget`` and a ``classmethod``'s or ``staticmethod``'s ``__func__`` are read in its place). Never raises."""
    try:
        if isinstance(func, property):
            func = func.fget
        if isinstance(func, classmethod | staticmethod):
            func = func.__func__
        if not isinstance(func, types.FunctionType):
            return None
        try:
            import annotationlib  # type: ignore[import-not-found]
        except ImportError:  # Python < 3.14
            annotations = func.__annotations__
        else:
            annotations = annotationlib.get_annotations(func, format=annotationlib.Format.STRING)
        return annotations.get("return") if isinstance(annotations, dict) else None
    except Exception:  # an ``__annotate__`` of the user's own that raises: nothing to read
        return None


def _decorator_annotations(model: type[BaseModel]) -> list[Any]:
    """The return annotations, unevaluated, of *model*'s ``@computed_field``s, ``@field_serializer``s and
    ``@model_serializer``s — which Pydantic evaluates when it completes the model, so a forward reference there keeps
    it incomplete too (issue #395): the ``return_type`` a decorator was given explicitly, otherwise the one its function
    declares (``_return_annotation()``). Read from ``__pydantic_decorators__`` only, no user code runs; any shape this
    does not expect contributes what was read so far. Never raises."""
    annotations: list[Any] = []
    try:
        decorators = model.__pydantic_decorators__
        groups = (decorators.computed_fields, decorators.field_serializers, decorators.model_serializers)
        for group in groups:
            for decorator in group.values():
                explicit = getattr(decorator.info, "return_type", PydanticUndefined)
                annotation = _return_annotation(decorator.func) if explicit is PydanticUndefined else explicit
                if annotation is not None:
                    annotations.append(annotation)
    except Exception:  # an internal shape of Pydantic's this does not know: nothing more to read
        pass
    return annotations


def _own_annotations(model: type[BaseModel]) -> list[Any]:
    """The annotations, unevaluated, Pydantic evaluates to complete *model*: its fields' (``_field_annotations()``)
    and the return annotations of its computed fields and serializers (``_decorator_annotations()``)."""
    return [*_field_annotations(model), *_decorator_annotations(model)]


def _alias_types() -> tuple[type, ...]:
    """The ``TypeAliasType`` classes this interpreter has: ``typing``'s (PEP 695, Python 3.12+) and that of
    ``typing_extensions`` when Pydantic loaded it (its backport, never imported here)."""
    found: list[type] = []
    for module in (typing, sys.modules.get("typing_extensions")):
        alias = getattr(module, "TypeAliasType", None)
        if isinstance(alias, type) and alias not in found:
            found.append(alias)
    return tuple(found)


def _is_typeddict(cls: type) -> bool:
    """Whether *cls* is a ``TypedDict``: ``typing``'s, or that of ``typing_extensions`` when Pydantic loaded it (its
    own class on some Python versions, which ``typing.is_typeddict()`` does not recognise)."""
    for module in (typing, sys.modules.get("typing_extensions")):
        check = getattr(module, "is_typeddict", None)
        if callable(check) and check(cls):
            return True
    return False


def _alias_value_text(alias: object) -> str | None:
    """The value of the type alias *alias* as written, unevaluated (``annotationlib``'s ``STRING`` format, Python
    3.14+); ``None`` before 3.14, for an alias without ``evaluate_value``, or when even that text cannot be read."""
    evaluate = getattr(alias, "evaluate_value", None)
    if evaluate is None:
        return None
    try:
        import annotationlib  # type: ignore[import-not-found]
    except ImportError:  # Python < 3.14
        return None
    try:
        text = annotationlib.call_evaluate_function(evaluate, annotationlib.Format.STRING)
    except Exception:  # an evaluation function that raises even for its text: the alias alone is remembered
        return None
    return text if isinstance(text, str) else None


def _module_namespace(obj: object) -> Mapping[str, Any]:
    """The namespace of the module *obj* (a class, an alias) was defined in; ``{}`` when that module is gone."""
    return getattr(sys.modules.get(getattr(obj, "__module__", None) or ""), "__dict__", {})


def _incomplete_dependencies(
    model: type[BaseModel], roots: Iterable[object] = (), caller: Mapping[str, Any] | None = None
) -> list[_Binding]:
    """What ``_complete_pending_checks()`` remembers of the models *model*'s fields reach and that are still incomplete
    (``B | None``, ``list[B]``, ``Annotated[B, …]``, and theirs in turn; issue #345), *roots* — the values its
    forward references resolved to — included: each such model, its module, and the names its own forward references
    mention in *caller* — the local names of the call (``_complete_pending_checks()``'s), with which Pydantic resolves
    them too (``model_rebuild(_types_namespace=…)``) — and in its module (``_bindings()``). A model left incomplete by another model, itself waiting for a name of its own
    module, completes once that model completes — it leaves this list — or once that name is defined in its module:
    either changes the result, so the failed attempt is not remembered past it.

    The walk goes through a type alias (issue #395: ``typing.TypeAliasType``, PEP 695's ``type BA = B | None``, and
    ``typing_extensions``'s backport) by its ``__value__`` — an alias whose value names a name still undefined is
    remembered with that name in its module; one whose value raises another error (``type BA = os.Missing``) never
    raises from here: the alias is remembered, with the names its value mentions in its module on Python 3.14+ —, and
    through the fields of a dataclass and of a ``TypedDict``, whose names are looked up in *caller* and their module
    alike. An alias whose value holds a forward reference (``TypeAliasType("BA", "C | None")``, ``list["C"] | None``,
    ``type BA = "C | None"``) is remembered with the names it mentions in *caller*, then in the alias's module: Pydantic
    resolves it with the alias's module as globals and the caller's names as locals. Only a name its value's own
    evaluation raises for (``type BA = Missing``) is looked up in the alias's module alone, which that evaluation
    reads."""
    aliases = _alias_types()
    local: Mapping[str, Any] = caller if caller is not None else {}
    found: list[_Binding] = []
    seen: set[int] = {id(model)}
    pending: list[Any] = [info.annotation for info in model.model_fields.values()]
    pending.extend(roots)
    while pending:
        annotation = pending.pop()
        container: dict[str, Any] | None = None
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            if id(annotation) in seen or annotation.__pydantic_complete__:
                continue
            seen.add(id(annotation))
            label = f"dependency {len(found)}"
            module = _module_namespace(annotation)
            found.extend(((label, annotation), (f"{label} module", module)))
            bindings, values = _bindings((local, module), _own_annotations(annotation), f"{label} ")
            found.extend(bindings)
            pending.extend(values)
            pending.extend(info.annotation for info in annotation.model_fields.values())
        elif aliases and isinstance(annotation, aliases):
            if id(annotation) in seen:
                continue
            seen.add(id(annotation))
            try:
                value = typing.cast(Any, annotation).__value__  # evaluated here: may raise
            except NameError as error:  # ``type BA = Missing``: the alias waits for that name in its module
                name = error.name or ""
                found.append((f"alias {len(found)} {name}", _lookup(_module_namespace(annotation), name)))
            except Exception:  # ``type BA = os.Missing``: never raised from here, the model's fields stay ``any``
                label = f"alias {len(found)}"
                found.append((label, annotation))
                text = _alias_value_text(annotation)
                if text is not None:  # the names its value mentions, in its module: defining one tries again
                    bindings, values = _bindings((_module_namespace(annotation),), [text], f"{label} ")
                    found.extend(bindings)
                    pending.extend(values)
            else:  # its forward references (``'C | None'``, ``list['C']``): the caller's local names, then its module
                bindings, values = _bindings((local, _module_namespace(annotation)), [value], f"alias {len(found)} ")
                found.extend(bindings)
                pending.extend(values)
                pending.append(value)
        elif isinstance(annotation, type) and dataclasses.is_dataclass(annotation):
            container = {field.name: field.type for field in dataclasses.fields(annotation)}
        elif isinstance(annotation, type) and _is_typeddict(annotation):
            container = _raw_annotations(annotation)
        else:
            origin = typing.get_origin(annotation)
            if aliases and isinstance(origin, aliases):  # ``BA[int]``: the alias itself, then its arguments
                pending.append(origin)
            pending.extend(typing.get_args(annotation))
        if container is not None:
            if id(annotation) in seen:
                continue
            seen.add(id(annotation))
            namespaces = (local, _module_namespace(annotation))
            bindings, values = _bindings(namespaces, container.values(), f"{len(found)} ")
            found.extend(bindings)
            pending.extend(values)
            pending.extend(container.values())
    return found


def _same_bindings(remembered: Sequence[_Binding] | None, current: Sequence[_Binding]) -> bool:
    """Whether *current* holds the bindings *remembered*: the same labels, each value the **same object** (``is``,
    never ``==``: a value's own equality may run user code, or not be a ``bool``; issue #395 — the remembered values
    are kept alive, so none can be freed and another land at its address)."""
    return (
        remembered is not None
        and len(remembered) == len(current)
        and all(old[0] == new[0] and old[1] is new[1] for old, new in zip(remembered, current, strict=True))
    )


def _snapshot_moment(instance: BaseModel) -> datetime | None:
    """The moment a time-travel read (``QuerySet.as_of()``) returned *instance* at; ``None`` for a current record (v0.26.0).

    The only reader of the private marker ``_surreal_as_of``: never read ``instance._surreal_as_of`` itself. An
    instance pickled by v0.25.x, whose models had no private attribute, may carry ``__pydantic_private__ = None``
    (``BaseSurrealModel.__setstate__`` repairs it when it is unpickled, but not one built otherwise), and
    Pydantic's ``__getattr__`` then raises ``TypeError`` on the attribute instead of answering.
    """
    return (instance.__pydantic_private__ or {}).get("_surreal_as_of")


def _write_refusals(call: str, *, view: bool = True, signup: bool = False) -> Callable[[Any], None]:
    """The model's own refusals of the instance write *call* (``"update()"``, named as the user wrote it), for
    ``invalidates(refuse=…)`` (issue #315).

    In this order: the materialized view (W1, :meth:`BaseSurrealModel._reject_view_write`; ``view=False`` for the
    relation helpers, which write the edge table), the snapshot (:meth:`BaseSurrealModel._reject_snapshot_write`),
    then, with ``signup=True`` (the full replaces :meth:`~BaseSurrealModel.update` and
    :meth:`~BaseSurrealModel.upsert`), SG1 (:meth:`BaseSurrealModel._reject_signup_excluded`). The wrapper calls it
    with the instance after ``routing.check_transaction()`` and before the write's tables are noted on the transaction
    or put in flight, so a refused write leaves the transaction as it was: no statement, no table noted for
    ``define_indexes(tx=…)`` (#304) or the query cache. A write decorated with it does not repeat these checks. The
    call's argument checks (a missing id, invalid patch operations…) run right after it, in the write's
    ``invalidates(refuse_args=…)`` (#320), so these refusals come first when both apply.
    """

    def refuse(instance: Any) -> None:
        if view:
            instance._reject_view_write(call)
        instance._reject_snapshot_write(call)
        if signup:
            instance._reject_signup_excluded()

    return refuse


# The argument checks of the instance writes, for ``invalidates(refuse_args=…)`` (issue #320). The wrapper calls each
# with the call's bound arguments, after the model's own refusals (``_write_refusals()``) and before the write's tables
# are noted on the transaction or put in flight: a call they refuse leaves the transaction as it was — no statement,
# no table noted for ``define_indexes(tx=…)`` (#304) or the query cache — and drops no cached read. Each keeps the
# order and the messages the method's body had; none sends anything or asks the transaction.

_UPDATE_WITHOUT_ID = "Can't update data, no id found."
_DELETE_WITHOUT_ID = "Can't delete data, no id found."
_PATCH_WITHOUT_ID = "patch() requires an explicit id (there is nothing to patch without one)."
_ATOMIC_WITHOUT_ID = "atomic operations require an explicit id."


def _save_arguments(arguments: Mapping[str, Any]) -> None:
    """``save()``: the ``server_values``/``extra_vars`` pair (:meth:`BaseSurrealModel._validate_server_values`), then a
    computed field or an edge endpoint among the server values."""
    instance, server_values = arguments["self"], arguments["server_values"]
    instance._validate_server_values(server_values, arguments["extra_vars"])
    if server_values:
        instance._reject_computed_writes(server_values, "save(server_values=)")


def _update_arguments(arguments: Mapping[str, Any]) -> None:
    """``update()``: an instance without an id. ``update()`` builds what it writes before it reads the id, so without
    an id the payload is built here first: one that cannot be built raises its own error, as before."""
    instance = arguments["self"]
    if instance.get_id() is None:
        instance._write_payload(replace=True)
        raise SurrealDbError(_UPDATE_WITHOUT_ID)


def _merge_arguments(arguments: Mapping[str, Any]) -> None:
    """``merge()``: a computed field or an edge endpoint among the fields, a ``str`` a rich field cannot read (#221),
    the ``server_values``/``extra_vars`` pair, a computed field or an endpoint among the server values, then an
    instance without an id."""
    instance, data, server_values = arguments["self"], arguments["data"], arguments["server_values"]
    instance._reject_computed_writes(data, "merge()")
    instance._typed_keywords(data, "merge()")
    instance._validate_server_values(server_values, arguments["extra_vars"])
    if server_values:
        instance._reject_computed_writes(server_values, "merge(server_values=)")
    if instance.get_id() is None:
        raise SurrealDbError(f"No Id for the data to merge: {data}")


def _patch_arguments(arguments: Mapping[str, Any]) -> None:
    """``patch()``: the JSON Patch document (:func:`~surreal_orm_lite.utils.validate_patch_operations`), the computed
    fields and edge endpoints it writes, then an instance without an id. ``patch()`` rewrites the pointers to columns
    before it reads the id, so without an id they are rewritten here first, as before."""
    instance, operations = arguments["self"], arguments["operations"]
    validate_patch_operations(operations)
    instance._reject_computed_patch(operations, "patch()")
    if instance.get_id() is None:
        instance._columns_for_patch(operations)
        raise SurrealDbError(_PATCH_WITHOUT_ID)


def _reject_duration_amount(field: str, amount: object) -> None:
    """Refuse a duration as ``atomic_increment()``'s amount (v0.23.0): SurrealDB 2.x ignores ``+=`` with a duration."""
    if isinstance(amount, (timedelta, SdkDuration, Duration)):
        raise TypeError(
            f"atomic_increment() adds a number, not a duration ({amount!r}): SurrealDB 2.x ignores += with a "
            "duration, so the result would differ between server lines. "
            f"Set the new value with merge({field}=…) instead."
        )


def _atomic_arguments(*, amount: bool = False, values: bool = False) -> Callable[[Mapping[str, Any]], None]:
    """An atomic helper's checks, in this order: a duration ``amount`` (``amount=True``: ``atomic_increment()``), the
    field (:meth:`BaseSurrealModel._validate_atomic_field`), a ``values`` that is not a list (``values=True``: the
    ``atomic_*_many()`` helpers), then an instance without an id. The helper's body reads the field's column and the
    list of values again for what it writes."""

    def refuse(arguments: Mapping[str, Any]) -> None:
        instance = arguments["self"]
        if amount:
            _reject_duration_amount(arguments["field"], arguments["amount"])
        instance._validate_atomic_field(arguments["field"])
        if values:
            instance._as_value_list(arguments["values"])
        if instance.get_id() is None:
            raise SurrealDbError(_ATOMIC_WITHOUT_ID)

    return refuse


def _delete_arguments(arguments: Mapping[str, Any]) -> None:
    """``delete()``: an instance without an id."""
    if arguments["self"].get_id() is None:
        raise SurrealDbError(_DELETE_WITHOUT_ID)


class SurrealConfigDict(ConfigDict, total=False):
    """
    SurrealConfigDict is a configuration dictionary for SurrealDB models.

    Every key is optional, for type checkers too (``total=False``, v0.22.0): set only the ones
    the model needs, e.g. ``SurrealConfigDict(table_name="purchased")``.

    Attributes:
        table_name (str | None): Override the table name; default: the class name. Full
            SurrealDB-ORM key (v0.22.0). Must be an identifier — checked when the class is
            defined — and inherited by subclasses unless they set their own.
        primary_key (str | None): The primary key field name for the model.
        access_name (str | None): Name of the DEFINE ACCESS method (v0.17.0).
        identifier_field (str | None): Field a user signs in with (v0.17.0).
        password_field (str | None): Field holding the password hash (v0.17.0).
        auth_algorithm (str | None): crypto:: hash family used by the access method.
        auth_duration_token (str | None): JWT lifetime, e.g. "15m".
        auth_duration_session (str | None): Session lifetime, e.g. "12h".
        auth_duration_grant (str | None): Refresh-grant lifetime; 3.x, WITH REFRESH only.
        with_refresh (bool | None): Emit WITH REFRESH — SurrealDB 3.x only.
        server_fields (list[str] | None): Columns the server owns (v0.18.0). They are dropped
            from implicit write payloads and hydrated back from the row the write returns,
            but stay writable when a caller names one explicitly.
        connection (str | None): The named connection this model reads and writes (v0.29.0,
            ``SurrealDBConnectionManager.add_connection()``); default: ``"default"``. Full
            SurrealDB-ORM key. Checked when the class is defined (a non-empty ``str``), inherited
            by subclasses unless they set their own; registered or not is checked at the model's
            first database call.
        events (Sequence[Event] | None): Server-side events of the model's table (v0.31.0) —
            ``Event(...)`` objects, rendered by ``event_ddl()`` and applied by ``define_events()``.
            Documented as ``Event`` in the full SurrealDB-ORM; here a ``SurrealConfigDict`` key, as
            every model option. Checked when the class is defined (a ``list`` or ``tuple`` of
            ``Event`` with distinct names), inherited by subclasses unless they set their own — a
            subclass with another table defines the same events on its own table.
        view_query (str | None): The SELECT of a materialized view (v0.32.0) — SurrealDB's
            DEFINE TABLE … AS SELECT: the model's table is computed by the server from this query
            and kept up to date as its source tables change. Full SurrealDB-ORM key. Checked when
            the class is defined; applied by define_view(); every write of the model raises
            TypeError. Inherited by subclasses unless they set their own (view_query=None makes a
            subclass an ordinary model).
        table_type (TableType | None): The table's type (v0.33.0) — the full SurrealDB-ORM's
            key and enum. TableType.RELATION on an edge model (BaseSurrealEdge), which implies it,
            so writing it is optional there. On another model, the member is returned by
            get_table_type() and takes effect in define_table() (v0.34.0): TYPE ANY for ANY, TYPE
            NORMAL for the others; a USER table is SCHEMAFULL and a HASH table SCHEMALESS unless
            schema_mode is declared. Checked when the class is defined (a TableType; RELATION on an
            edge only; none on a materialized view, v0.34.0).
        relation_in (str | list[str] | tuple[str, ...] | None): The tables an edge's in may come
            from (v0.33.0): SurrealDB's TYPE RELATION IN. Full SurrealDB-ORM key, on an edge model
            only. One table name, several separated by "|" ("person | company"), or a list or
            tuple of names; None, "", [] or () for any table. Checked when the class is defined
            (identifiers, each stripped; a repeated name is kept), inherited by subclasses unless
            they set their own (None or an empty value resets it).
        relation_out (str | list[str] | tuple[str, ...] | None): The tables an edge's out may
            point to (v0.33.0): TYPE RELATION OUT. Same forms and rules as relation_in.
        enforced (bool | None): Both endpoints of an edge must exist (v0.33.0): TYPE RELATION …
            ENFORCED. Full SurrealDB-ORM key, on an edge model only; inherited unless a subclass
            sets its own.
        schema_mode (SchemaMode | None): The table's schema mode (v0.34.0) — the full
            SurrealDB-ORM's key and enum: SchemaMode.SCHEMAFULL or SchemaMode.SCHEMALESS, applied by
            define_table(). None or left out: not declared — define_table() keeps the stored mode
            and a new table is SCHEMALESS (SurrealDB's default), unless table_type gives one (USER:
            SCHEMAFULL, HASH: SCHEMALESS); see get_schema_mode(). Checked when the class is
            defined: a SchemaMode (not a plain string), not SCHEMALESS on a TableType.USER table,
            not SCHEMAFULL with extra="allow", none on a materialized view.
        changefeed (str | None): The table's change feed (v0.34.0) — the full SurrealDB-ORM's
            key: a duration such as "7d" or "1h30m", optionally followed by " INCLUDE ORIGINAL" (in
            any case). Checked when the class is defined; get_changefeed() returns it normalised.
        permissions (Mapping[str, str] | None): The table's permissions (v0.34.0) — the full
            SurrealDB-ORM's key: an operation ("select", "create", "update", "delete") to "FULL",
            "NONE", "WHERE <condition>" or a bare condition; an operation left out is NONE, so {}
            declares PERMISSIONS NONE, while None or no key keeps the stored permissions. Checked
            when the class is defined (each condition one SurrealQL expression);
            get_permissions() returns the mapping as declared.
        comment (str | None): The table's COMMENT (v0.34.0) — the full SurrealDB-ORM's key.
            Checked when the class is defined (a str without a NUL character).
        flexible_fields (list[str] | tuple[str, ...] | None): The fields written FLEXIBLE on a
            SCHEMAFULL table (v0.34.0) — the full SurrealDB-ORM's key: object fields that keep the
            keys the model does not declare. The model's Python field names, checked when the
            class is defined (none on a materialized view); Field(json_schema_extra={"flexible":
            True}) requests it for one field.
        indexes (Sequence[Index] | None): The table's indexes (v0.35.0) — Index(...) objects with
            the full SurrealDB-ORM's CreateIndex arguments: plain, UNIQUE, full-text
            (search_analyzer=) and vector (hnsw=True, v0.36.0) indexes, rendered by index_ddl() and
            applied by define_indexes(). Checked when the class is defined: a list or tuple of
            Index with distinct names, none on a materialized view, at most one full-text index and
            one vector index per column (an aliased field counted under its column), one Analyzer
            object per analyzer name, and a vector index on a VectorField of the field's dimension
            and storage type (F32 when the index declares none). Inherited by
            subclasses unless they set their own (indexes=[] drops them) — a subclass with another
            table defines the same indexes on its own table.

    The five table keys of v0.34.0 are inherited by subclasses unless they set their own (None
    resets one to "not declared").
    """

    table_name: str | None
    " Override the table name; default: the class name. Full SurrealDB-ORM key. "

    connection: str | None
    ' The named connection this model reads and writes (v0.29.0); default: ``"default"``. Full SurrealDB-ORM key. '

    events: Sequence[Event] | None
    " Server-side events of the model's table (v0.31.0): Event(...) objects, applied by define_events(). "

    view_query: str | None
    " A materialized view's SELECT (v0.32.0): the model reads a table SurrealDB computes from it; its writes raise. Full SurrealDB-ORM key. "

    table_type: TableType | None
    " The table's type (v0.33.0): TableType.RELATION on an edge model, implied by BaseSurrealEdge. Full SurrealDB-ORM key. "

    relation_in: str | list[str] | tuple[str, ...] | None
    " The tables an edge's in may come from (v0.33.0): TYPE RELATION IN. An edge model only. Full SurrealDB-ORM key. "

    relation_out: str | list[str] | tuple[str, ...] | None
    " The tables an edge's out may point to (v0.33.0): TYPE RELATION OUT. An edge model only. Full SurrealDB-ORM key. "

    enforced: bool | None
    " Both endpoints must exist (v0.33.0): TYPE RELATION … ENFORCED. An edge model only. Full SurrealDB-ORM key. "

    schema_mode: SchemaMode | None
    " The table's schema mode (v0.34.0): SchemaMode.SCHEMAFULL or SCHEMALESS, applied by define_table(). Full SurrealDB-ORM key. "

    changefeed: str | None
    " The table's change feed (v0.34.0): a duration such as '7d', optionally ' INCLUDE ORIGINAL'. Full SurrealDB-ORM key. "

    permissions: Mapping[str, str] | None
    " The table's permissions (v0.34.0): operation -> 'FULL', 'NONE' or a condition; operations left out are NONE. Full SurrealDB-ORM key. "

    comment: str | None
    " The table's COMMENT (v0.34.0). Full SurrealDB-ORM key. "

    flexible_fields: list[str] | tuple[str, ...] | None
    " Fields written FLEXIBLE on a SCHEMAFULL table (v0.34.0): object fields that keep keys the model does not declare. Full SurrealDB-ORM key. "

    indexes: Sequence[Index] | None
    " The table's indexes (v0.35.0): Index(...) objects, applied by define_indexes(). "

    primary_key: str | None
    " The primary key field name for the model. "

    # --- v0.18.0: columns the server owns (see BaseSurrealModel.get_server_fields) ---
    server_fields: list[str] | None

    # --- v0.17.0: model-level authentication (see model_auth.AuthenticatedUserMixin) ---
    access_name: str | None
    identifier_field: str | None
    password_field: str | None
    auth_algorithm: str | None
    auth_duration_token: str | None
    auth_duration_session: str | None
    auth_duration_grant: str | None
    with_refresh: bool | None


class BaseSurrealModel(BaseModel):
    """
    Base class for models interacting with SurrealDB.
    """

    model_config = ConfigDict(populate_by_name=True)
    """Accept either name for an aliased field (v0.18.0).

    ``Field(alias="password_hash")`` renames the **column**, not the Python attribute, so both
    spellings have to validate: the Python name in application code, the alias when hydrating a
    row the server sent. Pydantic's default is alias-only, which would make ``User(password=…)``
    a validation error in the very code the alias exists to keep readable.
    """

    __surreal_computed__: typing.ClassVar[dict[str, str]] = {}
    """Computed field name → SurrealQL expression, collected by ``__init_subclass__``."""

    __surreal_edge__: typing.ClassVar[bool] = False
    """``True`` on :class:`~surreal_orm_lite.edge.BaseSurrealEdge` and its subclasses (v0.22.0).

    The internal marker the write paths, ``relate()`` and live hydration test to tell an edge
    model from a node, so they need not import ``edge.py`` (which imports this module).
    """

    __surreal_checks_pending__: typing.ClassVar[bool] = False
    """``True`` on a model Pydantic could not complete at its ``class`` statement, until it does and the vector checks
    accept it (issue #327).

    Set by ``__pydantic_init_subclass__`` when a field is still a forward reference: its vector checks then wait for
    ``__pydantic_on_complete__``, and the ORM completes the model before it reads its fields or its indexes
    (``_complete_pending_checks()``). Read from the class's own ``__dict__`` only, never inherited: a subclass is
    completed, and checked, on its own.
    """

    __surreal_failed_rebuild__: typing.ClassVar[tuple[_Binding, ...] | None] = None
    """The names a failed completion of ``_complete_pending_checks()`` could use (issues #345, #395), until they change.

    ``(label, value)`` pairs: the module's namespace, the value of each name the model's forward references mention
    in the caller's local names and in the module (``_bindings()``), and the incomplete models its fields reach with
    the names theirs mention in the caller's local names and in their modules — through type aliases too, a forward
    reference in an alias's value looked up in the caller's local names then in the alias's module
    (``_incomplete_dependencies()``) — the values themselves, kept alive and
    compared by identity (``_same_bindings()``). Set when ``model_rebuild()`` leaves the model incomplete (a name still
    undefined), removed once it completes. Read from the class's own ``__dict__`` only, never inherited: a subclass
    remembers its own attempt.
    """

    _surreal_as_of: datetime | None = PrivateAttr(default=None)
    """The moment a time-travel read (``QuerySet.as_of()``) returned this instance at; ``None`` for a current record (v0.26.0).

    Set by the QuerySet's time-travel reads only, on the instances they return and on the record models nested
    in their fields, such as a link ``fetch()`` resolves into a model-typed field (``QuerySet._mark_snapshots()``).
    Read it through :func:`_snapshot_moment`, never as an attribute: an instance pickled by v0.25.x has no
    private state. While it is set, the instance is a read-only snapshot: every write (``save()``, ``update()``,
    ``merge()``, ``patch()``, ``upsert()``, ``delete()``, the ``atomic_*()`` methods, ``relate()``,
    ``remove_relation()``, ``remove_all_relations()``, and ``QuerySet.bulk_create()``) raises ``SurrealDbError``
    before any signal or request; ``refresh()`` clears it. A private attribute, so it never reaches
    ``model_dump()`` or a write; ``model_copy()`` and ``pickle`` keep it, and Pydantic's ``==`` compares it.
    """

    def __setstate__(self, state: dict[Any, Any]) -> None:
        """Unpickle; an instance pickled before v0.26.0 has no snapshot marker: it is a current record (v0.26.0).

        v0.25.x models had no private attribute, so their pickled state holds ``__pydantic_private__: None``
        (or, on a model declaring its own, a dict without the marker). The marker is added as ``None``: such an
        instance equals a fresh equal one and writes as before the upgrade. A snapshot pickled by v0.26.0 keeps
        its moment, and a model's own private attributes are kept.
        """
        super().__setstate__(state)
        private = self.__pydantic_private__
        if private is None:
            # Pydantic's own __setstate__ sets this slot the same way (its __setattr__ refuses dunder names).
            object.__setattr__(self, "__pydantic_private__", {"_surreal_as_of": None})
        else:
            private.setdefault("_surreal_as_of", None)

    def _reject_snapshot_write(self, method: str) -> None:
        """Refuse *method* (named with its ``()``) on a snapshot, an instance read with ``as_of()`` (v0.26.0).

        Called at the start of every instance write — right after the materialized-view check of the writes that
        have one (:meth:`_reject_view_write`, v0.32.0) —, so no signal, transaction or request runs before it: by the
        write's ``invalidates(refuse=…)`` (:func:`_write_refusals`), before its tables are noted on the transaction, so
        a refused write leaves the transaction as it was (#315), and before the call's argument checks (a missing id,
        invalid patch operations…, #320). The marker is read through :func:`_snapshot_moment`,
        the only reader (an instance pickled by v0.25.x may have no private state).

        Raises:
            SurrealDbError: the instance holds the record as it was at a moment, not the current record.
        """
        moment = _snapshot_moment(self)
        if moment is not None:
            raise SurrealDbError(_time_travel.snapshot_write_refused(type(self).__name__, method, moment))

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Collect ``Computed(...)`` defaults before Pydantic builds the model.

        Runs inside ``type.__new__``, i.e. before Pydantic's ``ModelMetaclass`` finishes
        collecting fields — so replacing each sentinel with ``None`` here is what turns the
        attribute into an ordinary nullable field with a ``None`` default.

        Inherited expressions are merged first (bases in reverse MRO), then **this** class body
        decides every name it re-annotates: redeclaring a field with a new ``Computed(...)``
        overrides the parent's expression, and redeclaring it as an ordinary field demotes it
        back to a normal writable column. Without that second rule the field would keep being
        stripped from write payloads and rejected by the write guards, silently discarding the
        subclass's data.
        """
        collected: dict[str, str] = {}
        for base in reversed(cls.__mro__[1:]):
            # Same rule as for this class body below, applied to every base: a base that
            # re-annotates a name re-decides it. Merging the bases' verdicts alone would let
            # an *ordinary* redeclaration in a sibling base be ignored — with
            # ``class C(B, A)`` where ``B.x: str`` and ``A.x: Computed[str]``, Pydantic builds
            # a writable ``x`` while the verdict still called it computed, so ``x`` was
            # stripped from writes and ``merge(x=…)`` raised on a field the user owns.
            for name in _own_annotation_names(base):
                collected.pop(name, None)
            collected.update(getattr(base, "__surreal_computed__", None) or {})
        # A name this class re-annotates is re-decided below; drop the inherited verdict first.
        for name in _own_annotation_names(cls):
            collected.pop(name, None)
        for name, value in list(vars(cls).items()):
            if isinstance(value, _ComputedDefault):
                collected[name] = value.expression
                setattr(cls, name, None)
        cls.__surreal_computed__ = collected
        super().__init_subclass__(**kwargs)

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        """Check the table name once Pydantic has finished building the model (v0.22.0).

        ``__init_subclass__`` runs too early: the merged ``model_config`` does not exist yet.
        A bad name fails at the ``class`` statement rather than on the first query, because
        ``get_table_name()`` is interpolated into SurrealQL. The ``connection`` key (v0.29.0) is
        checked here too: a non-empty ``str``, or ``None`` for the default connection. So is the
        ``events`` key (v0.31.0): ``None``, or a ``list`` or ``tuple`` of ``Event`` with distinct
        names — an inherited value is checked again, the messages naming the subclass. So is the
        ``view_query`` key (v0.32.0): ``None``, or one ``SELECT`` (``schema.check_view_query()``)
        on a model that is not an edge, does not mix in ``AuthenticatedUserMixin`` and declares no
        computed field (``schema.check_view_config()``) — inherited values included. So are, right
        after it and on every model, the ``Vector`` markers of the fields (``vector.declared_vectors()``):
        a field holding two different markers, or a marker next to a type other than ``None`` in a
        union, is refused, naming it — inherited fields included, the message naming the subclass. So
        is then the ``indexes`` key (v0.35.0, ``search.check_indexes_config()``): ``None``, or a
        ``list`` or ``tuple`` of ``Index`` with distinct names, none on a view, one full-text index
        per column and one ``Analyzer`` definition per analyzer name, one vector index per column
        and, on a vector field of any spelling — a union with ``None`` included —, of its dimension
        and storage type (v0.36.0) — inherited values included, the messages naming the subclass.
        These two (``_check_vectors_and_indexes()``) read the fields Pydantic could resolve: when a
        field is still a forward reference, the model is incomplete and they run again once Pydantic
        completes it (``__pydantic_on_complete__()``, issue #327). So are the ``table_type``,
        ``relation_in``, ``relation_out`` and ``enforced`` keys (v0.33.0), when any of them is not ``None``: a
        ``TableType`` (``RELATION`` on an edge only), and the relation keys on an edge model only
        (``schema.check_relation_config()``). So are, on every model and after the relation keys,
        the ``schema_mode``, ``changefeed``, ``permissions``, ``comment`` and
        ``flexible_fields`` keys (v0.34.0), inherited values included (``schema.check_table_config()``):
        validated, never rewritten.

        The removed ``_table_name: ClassVar[str]`` (#421) raises ``TypeError`` first, naming ``table_name``
        (``_refuse_legacy_table_name()``).
        """
        super().__pydantic_init_subclass__(**kwargs)
        _refuse_legacy_table_name(cls)
        configured = cls.model_config.get("table_name")
        if configured is not None:
            _check_table_name(cls, "table_name", configured)
        connection = cls.model_config.get("connection")
        if connection is not None:
            check_config_connection(cls, connection)
        events = cls.model_config.get("events")
        if events is not None:
            check_events_config(cls, events)
        view_query = cls.model_config.get("view_query")
        if view_query is not None:
            # Imported here, only for a view model: model_auth sits above this module.
            from .model_auth import AuthenticatedUserMixin

            check_view_config(
                cls,
                view_query,
                edge=cls.__surreal_edge__,
                user=issubclass(cls, AuthenticatedUserMixin),
                computed=tuple(cls.__surreal_computed__),
            )
        cls._check_vectors_and_indexes()
        if not cls.__pydantic_complete__:
            # A field still a forward reference has no Vector marker yet: checked again once the model is complete.
            cls.__surreal_checks_pending__ = True
        relation = {key: cls.model_config.get(key) for key in ("table_type", "relation_in", "relation_out", "enforced")}
        if any(value is not None for value in relation.values()):
            check_relation_config(cls, edge=cls.__surreal_edge__, **relation)
        check_table_config(
            cls,
            view=view_query is not None,
            extra_allow=cls.model_config.get("extra") == "allow",
            table_type=relation["table_type"],
            schema_mode=cls.model_config.get("schema_mode"),
            changefeed=cls.model_config.get("changefeed"),
            permissions=cls.model_config.get("permissions"),
            comment=cls.model_config.get("comment"),
            flexible_fields=cls.model_config.get("flexible_fields"),
            fields=cls.model_fields,
        )

    @classmethod
    def _check_vectors_and_indexes(cls) -> None:
        """The vector checks of the ``class`` statement (v0.36.0; issues #318, #327), on the fields as Pydantic has
        resolved them.

        On every model, with or without indexes, the ``Vector`` markers of the fields (``vector.declared_vectors()``):
        a field whose markers are ambiguous is refused, naming the model and the field. Then the ``indexes`` key
        (``search.check_indexes_config()``), each vector index checked against its vector field's dimension and
        storage type. Run by ``__pydantic_init_subclass__``, and again by ``__pydantic_on_complete__`` on a model that
        a forward reference left incomplete there.
        """
        declared = declared_vectors(cls.__name__, cls.model_fields)
        indexes = cls.model_config.get("indexes")
        if indexes is not None:
            vectors = {cls.to_db_field(name): info for name, info in declared.items()}
            check_indexes_config(cls, indexes, view=cls._is_view(), column=cls.to_db_field, vectors=vectors)

    @classmethod
    def __pydantic_on_complete__(cls) -> None:
        """Run the vector checks of the ``class`` statement once Pydantic completes a model it could not complete
        there (issue #327).

        A field annotated with a forward reference (``e: "Later" = None``) has no ``Vector`` marker until Pydantic
        resolves the name and completes the model: at ``model_rebuild()``, at the model's first instantiation,
        validation or JSON schema, or when the ORM first reads its fields or its indexes
        (``_complete_pending_checks()``); Pydantic calls this hook then. ``_check_vectors_and_indexes()`` runs again on
        every field, with the refusals of the field written directly, raised from the call that completed the model.
        A model complete at its ``class`` statement is checked there only: Pydantic calls this hook first, before
        ``__pydantic_init_subclass__``, which has not asked for it (``__surreal_checks_pending__``).

        Pydantic marks the model complete before it calls this hook, so a refusal puts the model back as it was,
        incomplete: each of these calls completes it again and raises the same error. The refusal is never lost.
        """
        super().__pydantic_on_complete__()
        if not cls.__dict__.get("__surreal_checks_pending__", False):
            return
        try:
            cls._check_vectors_and_indexes()
        except BaseException:
            # Pydantic's own mocks for a model it could not complete: the next use rebuilds it, and so checks it again.
            # A private name of Pydantic's (issue #345): should a release move it, the refusal is still the error
            # raised, and the ORM's next call still checks the model again (``__pydantic_complete__`` is reset).
            cls.__pydantic_complete__ = False
            try:
                from pydantic._internal._mock_val_ser import set_model_mocks
            except ImportError:
                pass
            else:
                set_model_mocks(cls)
            raise
        cls.__surreal_checks_pending__ = False

    @classmethod
    def _complete_pending_checks(cls) -> None:
        """Complete a model whose vector checks still wait for Pydantic (issue #327), before the ORM reads its fields
        or its indexes: ``_table_ddl()`` and ``_table_columns()`` (behind ``table_ddl()``, ``define_table()``),
        ``get_indexes()`` (behind ``index_ddl()``, ``define_indexes()``, ``similar_to()``) and ``QuerySet()`` (every
        queryset) call it first.

        Pydantic completes a model that a forward reference left incomplete at its ``class`` statement at
        ``model_rebuild()`` or at its first instantiation, validation or JSON schema, never when the ORM writes its DDL
        or builds a query: ``define_table()`` would write the field's column ``any`` and ``define_indexes()`` a vector
        index its field contradicts, unchecked. So the model is rebuilt here as Pydantic's first instantiation rebuilds
        it — with the local names of the first caller outside the ORM (``utils.user_namespace()``), then the names of
        the model's module: a caller's local name wins, and the field keeps what it resolved to — and
        ``__pydantic_on_complete__()`` runs the checks: a refusal raises from here, at every call, the model staying
        incomplete. A name still undefined leaves the model incomplete, read as before, without an error, and the failed
        attempt is remembered (``__surreal_failed_rebuild__``, issues #345, #395): the next call tries again only once
        a name the model's forward references mention has changed — in the caller's local names or in the model's
        module, added, removed or bound to another object (``_bindings()``); other names never count, so a loop
        rebuilds once —, or a model its fields reach and that was still incomplete has completed or seen a name its own
        forward references mention change in the caller's local names or in its module (a link to a model of another
        module waiting for a name there, through a type alias — a forward reference in its value looked up in the
        caller's local names then in the alias's module —, a dataclass or a ``TypedDict`` too:
        ``_incomplete_dependencies()``), so repeated
        calls on unchanged names cost a lookup of those names, not a ``model_rebuild()``. The values are kept and
        compared by identity (``_same_bindings()``). A complete model costs one attribute read.

        Every model a forward reference left incomplete is completed, with or without a vector field: its columns get
        the resolved kinds (``define_table()`` writes ``int`` for ``score: "Score" = 0`` once ``Score = int`` is
        defined, not ``any``), and its links are resolved for the cross-connection check (``routing.linked_models()``),
        whether or not the model was instantiated first.
        """
        if cls.__pydantic_complete__ or not cls.__dict__.get("__surreal_checks_pending__", False):
            return
        caller = user_namespace()
        module = _module_namespace(cls)
        bindings, values = _bindings((caller, module), _own_annotations(cls), "")
        names = (("module", module), *bindings, *_incomplete_dependencies(cls, values, caller))
        if _same_bindings(cls.__dict__.get("__surreal_failed_rebuild__"), names):
            return
        cls.model_rebuild(raise_errors=False, _types_namespace=caller)
        if cls.__pydantic_complete__:
            cls.__surreal_failed_rebuild__ = None
        else:
            cls.__surreal_failed_rebuild__ = names

    @classmethod
    def get_computed_fields(cls) -> dict[str, str]:
        """Return ``{field_name: SurrealQL expression}`` for this model's computed fields.

        Declaration order, inherited fields first — except a field a subclass *redeclares*,
        which moves to the end (it is re-decided by the subclass body). Order only affects the
        sequence of generated DDL statements, never evaluation: SurrealDB evaluates computed
        fields alphabetically.

        Returns a copy — this is the single source of truth every write path consults. ``{}``
        for a model with no computed fields.
        """
        return dict(cls.__surreal_computed__)

    @classmethod
    def computed_field_ddl(cls, overwrite: bool = True) -> list[str]:
        """Render the ``DEFINE FIELD … VALUE`` statements for this model's computed fields.

        Pure: builds the SurrealQL and returns it without touching the database, so it can be
        printed, diffed, or fed into a migration. One statement per computed field, in
        declaration order; ``[]`` when the model has none.

        Args:
            overwrite: ``True`` (default) emits ``DEFINE FIELD OVERWRITE …`` — the model is the
                source of truth, so re-running converges the database onto the code and an
                edited expression takes effect. ``False`` emits ``DEFINE FIELD IF NOT EXISTS …``,
                which never disturbs an existing definition.

        Note:
            No ``TYPE`` clause is emitted: SurrealDB infers an optional type from the
            expression on both 2.6.x and 3.x. define_table() (v0.34.0) writes the computed field's TYPE.
        """
        computed = cls.get_computed_fields()
        if not computed:
            return []
        table = cls.get_table_name()
        validate_alias_name(table)
        clause = "OVERWRITE" if overwrite else "IF NOT EXISTS"
        statements: list[str] = []
        for name, expression in computed.items():
            column = cls.to_db_field(name)
            validate_alias_name(column)
            statements.append(f"DEFINE FIELD {clause} {column} ON {table} VALUE {expression};")
        return statements

    @classmethod
    @_cache.invalidates("cls", records=False)
    async def define_computed_fields(
        cls,
        overwrite: bool = True,
        tx: Transaction | None = None,
    ) -> list[str]:
        """Apply this model's computed-field definitions to the database.

        Runs the statements from :meth:`computed_field_ddl` and returns them. Safe to call at
        application start-up: with the default ``overwrite=True`` it is idempotent and
        converges the database onto the model. A model with no computed fields is a no-op
        returning ``[]``.

        Statements are executed one per call so a failure can name the offending field. The
        two server lines raise different SDK exceptions for a bad expression
        (``InternalError`` on 2.6.x, ``ValidationError`` on 3.x — both ``ServerError``), so
        both are normalised to :class:`SurrealDbError`.

        Args:
            overwrite: see :meth:`computed_field_ddl`.
            tx: optional transaction the DDL is run in. On a buffered transaction (HTTP or
                SurrealDB 2.6.x) the statements are deferred to commit, so an invalid
                expression surfaces there rather than here.

        Example:
            >>> await Player.define_computed_fields()
            ["DEFINE FIELD OVERWRITE full_name ON Player VALUE string::concat(...);"]
        """
        statements = cls.computed_field_ddl(overwrite=overwrite)
        if not statements:
            return []
        # Cheap even inside a transaction: get_client() returns the already-connected client.
        client = await cls._connection_manager().get_client()
        return await apply_ddl_statements(statements, client=client, tx=tx, what="computed field")

    # ==================== Server-side events (v0.31.0) ====================

    @classmethod
    def get_events(cls) -> tuple[Event, ...]:
        """Return the events declared in ``model_config = SurrealConfigDict(events=[...])``, in declaration order.

        A tuple; ``()`` when the model declares none. A subclass inherits its parent's events unless it sets
        ``events`` itself (``events=[]`` drops them).
        """
        events = cls.model_config.get("events")
        # Checked at the class statement: a list or tuple of Event, or None.
        return tuple(events) if isinstance(events, (list, tuple)) else ()

    @classmethod
    def event_ddl(cls, *, overwrite: bool = True) -> list[str]:
        """Render the ``DEFINE EVENT`` statements of this model's events on its table (v0.31.0).

        Pure: builds the SurrealQL without touching the database (no connection needed), the same text
        every time, so it can be printed, diffed or fed into a migration. One statement per event of
        :meth:`get_events`, in declaration order, each ``Event.ddl()`` on :meth:`get_table_name`; ``[]`` when the
        model declares none.

        Args:
            overwrite: ``True`` (default) emits ``DEFINE EVENT OVERWRITE …`` — the model is the source of truth,
                so re-running converges the database onto the code. ``False`` emits
                ``DEFINE EVENT IF NOT EXISTS …``, which never disturbs an existing definition.

        Example:
            >>> Account.event_ddl()
            ["DEFINE EVENT OVERWRITE `email_audit` ON `account` WHEN $before.email != $after.email THEN { … };"]
        """
        table = cls.get_table_name()
        return [event.ddl(table, overwrite=overwrite) for event in cls.get_events()]

    @classmethod
    async def define_events(cls, *, overwrite: bool = True, tx: Transaction | None = None) -> list[str]:
        """Apply this model's events to its table (v0.31.0) and return the statements applied.

        Runs the statements of :meth:`event_ddl` on the model's connection (the ``using()`` block's, else
        ``SurrealConfigDict(connection=…)``, else ``"default"``), one statement per call, in declaration order.
        Safe to call at application start-up: with the default ``overwrite=True`` it is idempotent and converges
        the database onto the model. A model without events is a no-op returning ``[]``, with no request. An event
        the model no longer declares is left in place: remove it with :meth:`remove_event`.

        The events' expressions are written into the DDL as given: they are trusted application code, never user
        input (``Event`` checks them for mistakes only). Applying needs a session allowed to define (a system
        user such as root, or a namespace or database ``OWNER``/``EDITOR``).

        Without *tx*, a refusal names the event and its table, never its statement, whose ``when`` and ``then``
        may hold a secret: ``Can't apply event definition: 'email_audit' on table 'account' -> <the server's
        reason>``. With *tx*, an error raised when the transaction ends gives the server's reason and the
        statement's position, without the server's excerpt of the statement (#278).

        Args:
            overwrite: see :meth:`event_ddl`.
            tx: optional transaction the statements are applied with. Without one, the first refusal stops the
                rest and the events before it stay defined.

        Raises:
            SurrealDbError: an event has ``async_mode=True`` and the connection runs SurrealDB 2.x or the
                embedded engine — before any DDL; *tx* belongs to another connection — before any request; the
                server refused a statement (``Can't apply event definition: …``). In a buffered transaction (*tx*
                over HTTP, on SurrealDB 2.x or the embedded engine) the statements are only queued: a refusal
                comes back when the block commits, as the transaction's own error, never as
                ``SurrealDbAuthenticationError``.
            SurrealDbAuthenticationError: the session may not define events.

        Example:
            >>> await Account.define_events()
            ["DEFINE EVENT OVERWRITE `email_audit` ON `account` WHEN $before.email != $after.email THEN { … };"]
        """
        check_transaction(cls, tx, f"{cls.__name__}.define_events()")
        statements = cls.event_ddl(overwrite=overwrite)
        if not statements:
            return []
        manager = cls._connection_manager()
        # Cheap even inside a transaction: get_client() returns the already-connected client.
        client = await manager.get_client()
        await ensure_async_events_supported(client, cls.get_events(), embedded=manager.is_embedded())
        subjects = [event_subject(event.name, cls.get_table_name()) for event in cls.get_events()]
        return await apply_ddl_statements(statements, client=client, tx=tx, what="event", classify=True, subjects=subjects)

    @classmethod
    async def remove_event(cls, event: str, *, missing_ok: bool = True, tx: Transaction | None = None) -> str:
        """Remove the event named *event* from this model's table (v0.31.0) and return the statement applied.

        Removal is by name: the event need not be declared in ``SurrealConfigDict(events=…)`` — removing an event
        the model no longer declares is the point. *event* is an identifier (letters, digits, underscores; not
        starting with a digit), checked before any request.

        Args:
            event: the event's name.
            missing_ok: ``True`` (default) emits ``REMOVE EVENT IF EXISTS …``, so a missing event is not an error;
                ``False`` raises ``SurrealDbNotFoundError`` for it.
            tx: optional transaction the statement is applied with.

        Raises:
            TypeError, ValueError: *event* is not an identifier, or *missing_ok* not a ``bool``.
            SurrealDbNotFoundError: ``missing_ok=False`` and the table has no such event.
            SurrealDbAuthenticationError: the session may not remove events.
            SurrealDbError: *tx* belongs to another connection — before any request; any other refusal. In a
                buffered transaction (*tx* over HTTP, on SurrealDB 2.x or the embedded engine) the statement is only
                queued: a refusal comes back when the block commits, as the transaction's own
                ``SurrealDbError``, never as ``SurrealDbNotFoundError`` or ``SurrealDbAuthenticationError`` —
                ``missing_ok=False`` included.

        Example:
            >>> await Account.remove_event("email_audit")
            'REMOVE EVENT IF EXISTS `email_audit` ON `account`;'
        """
        check_transaction(cls, tx, f"{cls.__name__}.remove_event()")
        table = cls.get_table_name()
        statement = remove_event_statement(event, table, missing_ok)
        client = await cls._connection_manager().get_client()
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

    # ==================== Table type (v0.33.0) ====================

    @classmethod
    def get_table_type(cls) -> TableType:
        """Return the model's table type (v0.33.0; the full SurrealDB-ORM's method).

        ``TableType.RELATION`` for an edge model (``BaseSurrealEdge``), whose table is SurrealDB's ``TYPE RELATION``;
        else ``SurrealConfigDict(table_type=…)``, else ``TableType.NORMAL``. A subclass inherits the key unless it sets
        its own (``table_type=None`` gives ``NORMAL`` back). On a node model the member takes effect in define_table()
        (v0.34.0): ``TYPE ANY`` for ``ANY``, ``TYPE NORMAL`` for the others; a ``USER`` table is ``SCHEMAFULL`` and a
        ``HASH`` table ``SCHEMALESS`` unless ``schema_mode`` is declared (:meth:`get_schema_mode`).
        """
        if cls.__surreal_edge__:
            return TableType.RELATION
        value = cls.model_config.get("table_type")
        # Checked at the class statement: a TableType or None.
        return value if isinstance(value, TableType) else TableType.NORMAL

    # ==================== Table clauses (v0.34.0) ====================

    @classmethod
    def get_schema_mode(cls) -> SchemaMode | None:
        """Return the model's schema mode (v0.34.0; the full SurrealDB-ORM's method).

        ``SurrealConfigDict(schema_mode=…)``; else ``SchemaMode.SCHEMAFULL`` for ``TableType.USER`` and
        ``SchemaMode.SCHEMALESS`` for ``TableType.HASH``; else ``None`` — not declared: ``define_table()`` keeps the
        stored mode, and a new table is ``SCHEMALESS`` (SurrealDB's default). A subclass inherits the key unless it sets
        its own (``schema_mode=None`` resets it).
        """
        value = cls.model_config.get("schema_mode")
        # Checked at the class statement: a SchemaMode or None.
        if isinstance(value, SchemaMode):
            return value
        table_type = cls.get_table_type()
        if table_type is TableType.USER:
            return SchemaMode.SCHEMAFULL
        if table_type is TableType.HASH:
            return SchemaMode.SCHEMALESS
        return None

    @classmethod
    def get_changefeed(cls) -> str | None:
        """Return the declared change feed, normalised (``'7d'``, ``'1h INCLUDE ORIGINAL'``), or ``None`` (v0.34.0; the
        full SurrealDB-ORM's method).

        For the full ORM's form, a bare duration such as ``'7d'`` written without extra spaces, it equals the declared
        string; ``INCLUDE ORIGINAL`` is written upper-case and whitespace runs are folded to one space.
        """
        value = cls.model_config.get("changefeed")
        return None if value is None else changefeed_text(value, model=cls)

    @classmethod
    def get_permissions(cls) -> dict[str, str]:
        """Return the declared permissions as given — a ``dict`` copy of ``SurrealConfigDict(permissions=…)`` — or
        ``{}`` when the model declares none (v0.34.0; the full SurrealDB-ORM's method and return).

        ``permissions={}`` also returns ``{}``: it declares ``PERMISSIONS NONE``, while a model without the key keeps
        the stored permissions. The result is a copy: changing it never changes the model.
        """
        value = cls.model_config.get("permissions")
        # Checked at the class statement: a Mapping or None.
        return dict(value) if isinstance(value, Mapping) else {}

    # ==================== Indexes and full-text search (v0.35.0) ====================

    @classmethod
    def get_indexes(cls) -> tuple[Index, ...]:
        """Return the indexes declared in ``model_config = SurrealConfigDict(indexes=[...])``, in declaration order
        (v0.35.0).

        A tuple; ``()`` when the model declares none. A subclass inherits its parent's indexes unless it sets
        ``indexes`` itself (``indexes=[]`` drops them); a subclass with another table defines the same indexes on its
        own table.

        A model a forward reference left incomplete at its ``class`` statement is completed first, and checked as the
        ``class`` statement checks a vector field (issue #327): its refusal raises here, as from :meth:`index_ddl`,
        :meth:`define_indexes` and ``similar_to()``.
        """
        cls._complete_pending_checks()
        indexes = cls.model_config.get("indexes")
        # Checked at the class statement: a list or tuple of Index, or None.
        return tuple(indexes) if isinstance(indexes, (list, tuple)) else ()

    @classmethod
    def index_ddl(cls, *, overwrite: bool = True, line: Literal[2, 3] = 3) -> list[str]:
        """Render the ``DEFINE ANALYZER`` and ``DEFINE INDEX`` statements of this model's indexes (v0.35.0).

        Pure: builds the SurrealQL without touching the database (no connection needed), the same text every time,
        so it can be printed, diffed or fed into a migration — the statements a fresh database receives. First the
        analyzers the indexes of :meth:`get_indexes` hold as ``Analyzer`` objects, each name once, in declaration
        order (an analyzer named by a ``str`` is the database's and is not rendered); then one ``DEFINE INDEX`` per
        index, in declaration order, on :meth:`get_table_name`, each field written as its column (an aliased field
        under its alias, each dotted segment in backticks). ``[]`` when the model declares none.

        Args:
            overwrite: ``True`` (default) emits ``OVERWRITE`` in each statement, which redefines what exists.
                ``False`` emits ``IF NOT EXISTS``, which leaves an existing analyzer or index as it is.
            line: the SurrealDB major line the statements are for: a full-text index is written ``FULLTEXT`` for
                ``3`` (default) and ``SEARCH`` for ``2`` — SurrealDB 2.x and the embedded engine of the SDK's 2.x
                range; each line refuses the other's keyword.

        Raises:
            TypeError: *overwrite* is not a ``bool``; *line* is not an ``int`` (a ``bool`` included).
            ValueError: *line* is an ``int`` other than 2 or 3.

        Example:
            >>> print("\\n".join(Article.index_ddl()))
            DEFINE ANALYZER OVERWRITE `english` TOKENIZERS class,blank FILTERS lowercase,ascii,snowball(english);
            DEFINE INDEX OVERWRITE `article_title` ON `article` FIELDS `title` FULLTEXT ANALYZER `english` BM25 HIGHLIGHTS;
        """
        return model_index_statements(
            cls.get_indexes(), cls.get_table_name(), column=cls.to_db_field, overwrite=overwrite, line=line
        )

    @classmethod
    async def define_indexes(cls, *, overwrite: bool = True, tx: Transaction | None = None) -> list[str]:
        """Apply this model's analyzers and indexes (v0.35.0), redefining only what changed, and return the statements
        applied — or queued, with a buffered transaction — in the order sent; ``[]`` when nothing changed.

        On the model's connection (the ``using()`` block's, else ``SurrealConfigDict(connection=…)``, else
        ``"default"``), compares, then applies. It reads ``INFO FOR DB`` once (the stored analyzers), the line once
        (``client.version()``, only when a full-text index is declared: ``FULLTEXT`` on SurrealDB 3.x, ``SEARCH`` on 2.x
        and the embedded engine), and ``INFO FOR TABLE`` once (the table's indexes) — committed state, outside any
        transaction. Then, one statement per call: each ``Analyzer`` the indexes hold that the database lacks
        (``DEFINE ANALYZER``) or stores differently (``DEFINE ANALYZER OVERWRITE``); each index the table lacks
        (``DEFINE INDEX``) or holds differently (``DEFINE INDEX OVERWRITE``). An analyzer or index stored in a
        definition the ORM cannot read back counts as different.

        **A changed analyzer.** SurrealDB leaves the records indexed before a redefinition with their old tokens — a
        search tokenised the new way misses them — until the index is rebuilt. So a redefined analyzer rebuilds every
        index of the database that uses it: ``INFO FOR TABLE`` of every other table (one request each, only then), and
        ``REBUILD INDEX`` for each of their indexes using it (sorted by table then index) before the index definitions,
        then for each unchanged index of this table using it after them (the declared ones in declaration order, then
        the others). One warning per redefined analyzer names the indexes rebuilt, in the order applied — the indexes
        this call defines with it included, which their ``DEFINE INDEX OVERWRITE`` rebuilds (logger
        ``surreal_orm_lite.search``). A rebuild re-reads the table — seconds per thousands of records on SurrealDB 2.x
        and the embedded engine.

        **Safe at start-up.** On an unchanged database the call sends the reads alone and returns ``[]``: an equal
        index is never redefined, since redefining a full-text index rebuilds it — seconds per thousands of records on
        SurrealDB 2.x and the embedded engine, whose BM25 statistics each rebuild also inflates. Nothing is removed: an
        index or analyzer the model no longer declares stays (:meth:`remove_index`). An analyzer belongs to the
        database: declare each one once (a module constant) and reference that object from every index that uses it —
        two models declaring two definitions of one name would redefine it in turn, each time rebuilding every index
        that uses it (the warning shows it).

        **Call** :meth:`define_table` **(or** ``define_relation()`` **for an edge model) before** ``define_indexes()``:
        on a table that does not exist yet, SurrealDB's ``DEFINE INDEX`` creates it ``TYPE ANY SCHEMALESS PERMISSIONS
        NONE``, which ``define_table()`` replaces (keeping the indexes) but ``define_table(overwrite=False)`` leaves as
        it is.

        Before any DDL (nothing sent but the reads): an index that names by ``str`` an analyzer neither the database
        nor the model's ``Analyzer`` objects define is refused; with *tx*, an analyzer to define or redefine is refused
        — SurrealDB builds an index with the analyzers committed before the transaction began: define it first,
        outside the block. With *tx*, an index to define or redefine (one removed in the block included) is also refused
        when the transaction has already written records to the model's table — an ORM write (``save()``,
        ``objects(tx=…).bulk_create()``, …) or one noted on every table; a definition such as ``define_table(tx=…)``
        does not count, nor does a raw ``tx.add()``, which the ORM does not track: SurrealDB servers do not index the
        records a transaction wrote before the index was defined, which stay out of it after the commit — a server
        defect (surrealdb/surrealdb#7618 on 3.x, the same on 2.x; the embedded engine indexes them). Every kind of
        index is refused, not only a full-text one: a search would miss those records, and a ``UNIQUE`` index would
        not enforce uniqueness for them. The refusal does not fail the transaction; call ``define_indexes()`` without
        *tx* first. With *tx* and the analyzers in place, the index statements join the transaction — applied at once
        in an interactive one (WebSocket, SurrealDB 3.x), at the commit in a buffered one (HTTP, SurrealDB 2.x, the
        embedded engine), where a refusal comes back as the transaction's own error; a block that raises applies
        nothing. On SurrealDB 2.x, a write to a table that held records, after its index in the same block, fails the
        commit with a retryable ``SurrealDbConflictError`` that a retry meets again; on an empty table it commits, as on
        3.x. In a buffered transaction an index queued earlier in the block is not seen by the reads, and is queued
        again (the same statement). Every cached read is dropped.

        **An index removed in the transaction.** With *tx*, an index :meth:`remove_index` removed with the same *tx*
        counts as missing, although the committed state the reads see still holds it: it is defined again after its
        removal (``DEFINE INDEX OVERWRITE``, or ``IF NOT EXISTS`` without *overwrite*), so the commit keeps it; a later
        call in the block compares it with committed state again. Only an index this model declares is defined again:
        another model's on the same table comes back with that model's ``define_indexes(tx=…)``, and one no model
        declares stays removed. A raw ``tx.add("REMOVE INDEX …")`` is not tracked. On SurrealDB 2.x, on a table that
        held records, a block that removes an index and defines it again fails the commit with a retryable
        ``SurrealDbConflictError`` that a retry meets again: nothing of the block is committed and the index stands as
        before; on an empty table it commits, as on 3.x.

        **An analyzer changed in the transaction** (issue #323). With *tx*, an analyzer
        ``SurrealDBConnectionManager.remove_analyzer()`` removed with the same *tx* counts as missing, although committed
        state still holds it: an index using it is refused before any DDL — an ``Analyzer`` object as one to define in a
        transaction, a name by ``str`` as one that does not exist — instead of standing without it after the commit,
        which would refuse every write to the table. An index to define (or redefine) whose analyzer
        ``define_analyzer()`` redefined with the same *tx* is refused too, whether the model declares it or names it:
        SurrealDB would build it with the committed definition. Call ``define_analyzer()`` without *tx* first.

        **The indexes defined in the transaction** (issue #329). With *tx*, the transaction notes each index this call
        defines or redefines, with its analyzer, once the statements are applied or queued — nothing when the call
        refuses or a statement is refused at once. ``remove_analyzer()`` and ``define_analyzer()`` with the same *tx*
        count those indexes, although committed state does not hold them yet (or holds them with another analyzer):
        removing or redefining their analyzer later in the block is refused before any DDL, on every engine. An index
        :meth:`remove_index` then removes with the same *tx* no longer counts. Without *overwrite*, an index defined
        with ``IF NOT EXISTS`` keeps the block's earlier definition — another model's on the same table, with another
        analyzer — and so does the note: that index counts with the analyzer the block gave it first.

        Names are written in backticks, filters re-rendered from a closed grammar, numbers from Python numbers,
        comments as string literals. A refusal names the analyzer or the index and its table, never the statement:
        ``Can't apply index definition: 'post_title' on table 'post' -> <reason>``. Applying needs a session allowed to
        read the definitions and to define (a system user such as root, or a namespace or database
        ``OWNER``/``EDITOR``).

        Args:
            overwrite: ``True`` (default) redefines a changed analyzer or index — the model wins. ``False`` defines
                what is missing (``IF NOT EXISTS``) and leaves what exists as it is.
            tx: optional transaction the index statements are applied with; the reads happen before anything is
                queued. An index :meth:`remove_index` removed with it counts as missing, and so does an analyzer
                ``remove_analyzer()`` removed with it. It notes the indexes defined, for ``remove_analyzer()`` and
                ``define_analyzer()``.

        Raises:
            TypeError: *overwrite* is not a ``bool`` — before any request.
            SurrealDbError: *tx* belongs to another connection — before any request; an analyzer named by ``str`` does
                not exist (one removed in the block included), or *tx* is given and an analyzer must be defined or
                redefined (likewise), or an index must be defined or redefined with an analyzer
                ``define_analyzer(tx=…)`` redefined in the block, or after the transaction wrote records to the
                model's table (one removed in the block included; the message names the model and the table) — before
                any DDL; the server refused a statement (``Can't apply analyzer definition: …``, ``Can't apply index
                definition: …``, ``Can't apply index rebuild: …``).
            SurrealDbAuthenticationError: the session may not read the definitions or define the analyzers and
                indexes.

        Example:
            >>> table = await Article.define_table()  # the table first
            >>> await Article.define_indexes()
            ['DEFINE ANALYZER OVERWRITE `english` TOKENIZERS class,blank FILTERS lowercase,ascii,snowball(english);',
             'DEFINE INDEX OVERWRITE `article_title` ON `article` FIELDS `title` FULLTEXT ANALYZER `english` BM25 HIGHLIGHTS;']
            >>> await Article.define_indexes()
            []
        """
        # Every check comes before the cache write of _define_indexes(): invalidates("all") checks no transaction, and
        # a refused call — or a model without indexes — leaves the cache as it is.
        check_transaction(cls, tx, f"{cls.__name__}.define_indexes()")
        checked_overwrite(overwrite)
        if not cls.get_indexes():
            return []
        return await cls._define_indexes(overwrite=overwrite, tx=tx)

    @classmethod
    @_cache.invalidates("all")
    async def _define_indexes(cls, *, overwrite: bool, tx: Transaction | None) -> list[str]:
        """The body of :meth:`define_indexes` for a model that declares indexes, its transaction and *overwrite*
        checked: compare with ``INFO``, then apply. Every cached read is dropped around it — a rebuilt index may serve
        any table's ``search()``."""
        indexes = cls.get_indexes()
        table = cls.get_table_name()
        # Cheap even inside a transaction: get_client() returns the already-connected client.
        client = await cls._connection_manager().get_client()
        stored_analyzers, tables = await read_database_info(client, what="index", kind="definition", subject=f"table {table!r}")
        # Issue #323: an analyzer remove_analyzer(tx=…) removed in this transaction still stands in committed state; it is
        # missing once the transaction commits, so an index using it is refused below — never defined without it.
        stored_analyzers = analyzers_after_removals(stored_analyzers, tx)
        analyzers = declared_analyzers(indexes)
        check_named_analyzers(indexes, analyzers, stored_analyzers, table=table)
        define, redefine = plan_analyzers(analyzers, stored_analyzers, overwrite)
        changed = [analyzer for analyzer in analyzers if analyzer in define or analyzer in redefine]
        if tx is not None and changed:
            raise SurrealDbError(transaction_analyzer_refused(cls.__name__, changed[0].name))
        keyword = "FULLTEXT"
        if any(index.search_analyzer is not None for index in indexes):
            keyword = fulltext_keyword(_time_travel.line_major(await client.version()))
        stored_indexes = await read_table_indexes(client, table, what="index", kind="definition")
        # Issue #312: an index remove_index(tx=…) removed in this transaction still stands in committed state; it is
        # missing once the transaction commits, so it is planned as missing (DEFINE INDEX after the removal).
        removed = tx._indexes_removed(table) if isinstance(tx, Transaction) else frozenset()
        if removed:
            stored_indexes = {name: state for name, state in stored_indexes.items() if name not in removed}
        redefined = {analyzer.name for analyzer in redefine}
        definitions, rebuilds = plan_indexes(
            indexes,
            table,
            stored_indexes,
            column=cls.to_db_field,
            overwrite=overwrite,
            keyword=keyword,
            redefined=redefined,
        )
        analyzer_of = {index.name: index.analyzer_name or "" for index in indexes}
        # Issue #323: the servers build an index with the analyzers committed before the transaction began, not with
        # one define_analyzer(tx=…) redefined in it.
        check_analyzers_redefined_in(tx, cls.__name__, table, definitions, analyzer_of)
        # Issue #304: SurrealDB servers do not index the records a transaction wrote before the index was defined.
        # Under tx the analyzers are in place (refused above otherwise), so the definitions are all that would join it.
        if tx is not None and definitions:
            written = tx._records_written() if isinstance(tx, Transaction) else frozenset()
            if written is None or table in written:
                raise SurrealDbError(transaction_write_refused(cls.__name__, table))
        # A redefined analyzer leaves every index using it with its old tokens: the table's declared indexes (above),
        # its other indexes (another model's, or defined by hand), and every other table's — one INFO FOR TABLE each.
        # Issue #304: an index this call redefines is rebuilt by its DEFINE INDEX OVERWRITE; the warning names it too.
        redefined_indexes = [(table, name, analyzer_of[name]) for name, _ in definitions if analyzer_of[name] in redefined]
        own_rebuilds = [(table, name, analyzer_of[name]) for name, _ in rebuilds]
        own_rebuilds += stored_indexes_using(table, stored_indexes, redefined, skip=analyzer_of)
        other_rebuilds: list[tuple[str, str, str]] = []
        if redefined:
            others = [name for name in tables if name != table]
            other_rebuilds = await indexes_using(client, others, redefined, what="index", kind="rebuild")
        applied = await apply_analyzers(client, tx, define, redefine, overwrite)
        applied += await apply_rebuilds(client, tx, other_rebuilds)
        applied += await apply_ddl_statements(
            [statement for _, statement in definitions],
            client=client,
            tx=tx,
            what="index",
            classify=True,
            subjects=[index_subject(name, table) for name, _ in definitions],
        )
        if isinstance(tx, Transaction):
            # Noted once applied or queued: every refusal above notes nothing. Issue #312: an index defined again is no
            # longer missing (its removal is forgotten). Issue #329: remove_analyzer(tx=…) and define_analyzer(tx=…)
            # read committed state, which does not hold these definitions yet, or holds them with another analyzer.
            # Without overwrite, each is a DEFINE INDEX IF NOT EXISTS: one this block defined earlier stays as it was.
            for name, _ in definitions:
                tx._note_index_definition(table, name, analyzer_of[name], if_not_exists=not overwrite)
        applied += await apply_rebuilds(client, tx, own_rebuilds)
        warn_redefined(redefine, [*other_rebuilds, *redefined_indexes, *own_rebuilds])
        return applied

    @classmethod
    @_cache.invalidates("cls", records=False)
    async def remove_index(cls, name: str, *, missing_ok: bool = True, tx: Transaction | None = None) -> str:
        """Remove the index named *name* from this model's table (v0.35.0) and return the statement applied.

        Sends ``REMOVE INDEX [IF EXISTS] `<name>` ON `<table>`;`` on the model's connection. Removal is by name: the
        index need not be declared in ``SurrealConfigDict(indexes=…)`` — removing an index the model no longer declares
        is the point; :meth:`define_indexes` never removes one. *name* is an identifier (letters, digits, underscores;
        not starting with a digit), checked before any request. The model's cached reads are dropped. A ``search()`` of
        the field afterwards raises ``SurrealDbError`` until an index covers it again.

        With *tx*, the transaction notes the removal: :meth:`define_indexes` called later with the same *tx* counts the
        index as missing, although committed state still holds it, and defines it again after the removal when its
        model declares it — so removing an index and defining it again in one block keeps it. On SurrealDB 2.x, on a
        table that held records, such a block fails the commit with a retryable ``SurrealDbConflictError`` that a retry
        meets again, and nothing of it is committed. On SurrealDB 3.x, the reverse — a block that defines an index
        (:meth:`define_indexes`) and then removes it — fails the commit the same way, whatever the table holds; 2.x and
        the embedded engine commit it when the index was not stored before the block. When it was, and the block
        redefined it before removing it, 2.x fails the commit the same way on a table that held records, the index
        standing as before, and the embedded engine commits it. ``SurrealDBConnectionManager.remove_analyzer(tx=…)`` and
        ``define_analyzer(tx=…)`` read the note too: the removed index no longer counts as one using the analyzer (issue
        #323); once the block has removed or redefined that analyzer, :meth:`define_indexes` refuses to define the index
        again in it. A raw ``tx.add("REMOVE INDEX …")`` is not noted.

        Args:
            name: the index's name.
            missing_ok: ``True`` (default) emits ``REMOVE INDEX IF EXISTS …``, so a missing index is not an error;
                ``False`` raises ``SurrealDbNotFoundError`` for it.
            tx: optional transaction the statement is applied with; it notes the removal for
                :meth:`define_indexes`, ``remove_analyzer()`` and ``define_analyzer()``.

        Raises:
            TypeError, ValueError: *name* is not an identifier, or *missing_ok* not a ``bool`` — before any request.
            SurrealDbNotFoundError: ``missing_ok=False`` and the table has no such index.
            SurrealDbAuthenticationError: the session may not remove indexes.
            SurrealDbError: *tx* belongs to another connection — before any request; any other refusal (``Can't apply
                index removal: '<name>' on table '<table>' -> <reason>``). In a buffered transaction (*tx* over HTTP, on
                SurrealDB 2.x or the embedded engine) the statement is only queued: a refusal comes back when the block
                commits, as the transaction's own ``SurrealDbError``, never as ``SurrealDbNotFoundError`` or
                ``SurrealDbAuthenticationError`` — ``missing_ok=False`` included.

        Example:
            >>> await Article.remove_index("article_title")
            'REMOVE INDEX IF EXISTS `article_title` ON `article`;'
        """
        check_transaction(cls, tx, f"{cls.__name__}.remove_index()")
        table = cls.get_table_name()
        statement = remove_index_statement(name, table, missing_ok)
        client = await cls._connection_manager().get_client()
        await apply_ddl_statements(
            [statement],
            client=client,
            tx=tx,
            what="index",
            kind="removal",
            classify=True,
            subjects=[index_subject(name, table)],
        )
        if isinstance(tx, Transaction):
            # Issue #312: define_indexes(tx=…) reads committed state, where the index still stands.
            tx._note_index_removal(table, name)
        return statement

    # ==================== Materialized views (v0.32.0) ====================

    @classmethod
    def get_view_query(cls) -> str | None:
        """Return the ``SELECT`` of this model's materialized view, or ``None`` for an ordinary model (v0.32.0).

        A model with ``model_config = SurrealConfigDict(view_query="SELECT …")`` reads a table SurrealDB computes
        from that query (``DEFINE TABLE … AS SELECT``) and keeps up to date as the tables it selects from change;
        every write of the model raises ``TypeError`` — write to those tables instead. The query is returned
        stripped, one final ``;`` dropped: the text :meth:`view_ddl` embeds. A subclass inherits it unless it sets
        its own (``view_query=None`` makes the subclass an ordinary model).
        """
        value = cls.model_config.get("view_query")
        if value is None:
            return None
        # Checked at the class statement, so this only strips the text.
        return check_view_query(value, model=cls.__name__)

    @classmethod
    def _is_view(cls) -> bool:
        """``True`` when the model is a materialized view — ``view_query`` is set (v0.32.0; the full ORM's name).

        The same answer as ``get_view_query() is not None``, without reading the query again: ``view_query`` was
        checked when the class was defined.
        """
        return cls.model_config.get("view_query") is not None

    @classmethod
    def _reject_view_write(cls, call: str) -> None:
        """Refuse *call* (``"save()"``, ``"objects().bulk_update()"``) on a materialized view model (v0.32.0).

        SurrealDB computes a view's records from its ``view_query``, so the ORM never writes them: the first statement
        of every ORM write of the model — the instance writes and the queryset's — before the snapshot check, any
        signal, transaction use or request. Every one runs it through its ``invalidates(refuse=…)`` — an instance write
        through :func:`_write_refusals` (#315), ``bulk_create()``, ``bulk_update()``, ``bulk_delete()``, ``patch()``
        and ``delete_table()`` through ``query_set._queryset_refusals()`` (#320) —, before its table is noted on the
        transaction or put in flight: a refused write leaves the transaction as it was and drops no cached read.
        ``update_or_create()`` and ``get_or_create()`` run it at their start, before any lookup. It comes before the
        call's argument checks too. The relation helpers write the edge table, not the view, and stay allowed; raw
        SurrealQL is never guarded.

        Raises:
            TypeError: the model is a materialized view (W1, naming the class and *call*).
        """
        if cls._is_view():
            raise TypeError(view_write_refused(cls.get_table_name(), f"{cls.__name__}.{call}"))

    @classmethod
    def _reject_signup_excluded(cls) -> None:
        """SG1 (#296, #299, #310) on an auth model (``AuthenticatedUserMixin``): refuse it when a field SIGNUP writes is
        one ``Field(exclude=True)`` keeps out of ``model_dump()`` (``_refuse_signup_fields_excluded()``); nothing on any
        other model. Pure.

        Called by :meth:`_table_ddl`, after its other refusals, and by the full replaces :meth:`update` and
        :meth:`upsert`, right after the view and snapshot checks — before any signal, transaction use or request: they
        write what ``model_dump()`` writes, so they would drop the stored value of such a field (a password hash, and
        every later signin fails). There it runs in their ``invalidates(refuse=…)`` (:func:`_write_refusals`), before
        the model's table is noted on the transaction: a refused ``update(tx=…)`` or ``upsert(tx=…)`` leaves nothing on
        the transaction — no statement, and no table noted for ``define_indexes(tx=…)`` or the query cache (#315).

        Raises:
            TypeError: the auth model and those fields, in declaration order (``schema.signup_excluded_refused()``).
        """
        if issubclass(cls, _auth_mixin()):
            cls._refuse_signup_fields_excluded()

    @classmethod
    def _require_view(cls, method: str) -> str:
        """The model's view query (:meth:`get_view_query`), or V11 naming *method* (``"view_ddl()"``) (v0.32.0).

        Raises:
            TypeError: the model is not a materialized view (no ``view_query``).
        """
        query = cls.get_view_query()
        if query is None:
            raise TypeError(
                f'{cls.__name__} is not a materialized view: set model_config = SurrealConfigDict(view_query="SELECT …") '
                f"to use {method}."
            )
        return query

    @classmethod
    def view_ddl(cls, *, overwrite: bool = True) -> str:
        """Render the ``DEFINE TABLE … AS (…)`` statement of this materialized view (v0.32.0).

        Pure: builds the SurrealQL without touching the database (no connection needed), the same text every time,
        so it can be printed, diffed or fed into a migration. ``DEFINE TABLE {OVERWRITE | IF NOT EXISTS} `<table>`
        AS (<query>)[ COMMENT '…'][ CHANGEFEED …][ PERMISSIONS …];`` — the table of :meth:`get_table_name` in
        backticks, :meth:`get_view_query` inside one pair of parentheses (the full SurrealDB-ORM's form), then the
        clauses the model declares with ``comment``, ``changefeed`` and ``permissions`` (v0.34.0; none for a model
        without them). SurrealDB computes the view's records from the query and keeps them up to date as the tables it
        selects from change; every write of the model raises ``TypeError``. Applied by hand, ``OVERWRITE`` resets the
        clauses it does not write: :meth:`define_view` keeps them.

        The query is written into the DDL as declared: a view's query is trusted application code, never user
        input. The check made when the class was defined catches mistakes — unbalanced brackets, a comment that
        would swallow the parenthesis the ORM appends, a second statement where one SELECT is expected — and is not
        an injection defence. To filter on a value, store it in a record or a ``DEFINE PARAM`` and read it from the
        query; never format it into the text. The declared clauses are checked the same way when the class is
        defined (a comment without NUL, a change feed SurrealDB reads, each permission rule one condition).

        Args:
            overwrite: ``True`` (default) emits ``DEFINE TABLE OVERWRITE …``, which recomputes the view from the
                query — the model is the source of truth, so re-running converges the database onto the code.
                ``False`` emits ``DEFINE TABLE IF NOT EXISTS …``, which leaves an existing table as it is.

        Raises:
            TypeError: the model is not a materialized view (no ``view_query``); *overwrite* is not a ``bool``.

        Example:
            >>> OrderStats.view_ddl()
            'DEFINE TABLE OVERWRITE `order_stats` AS (SELECT status, count() AS total FROM orders GROUP BY status);'
        """
        query = cls._require_view("view_ddl()")
        return view_statement(cls.get_table_name(), query, overwrite, clauses=cls._declared_table_clauses())

    @classmethod
    @_cache.invalidates("cls", records=False)
    async def define_view(cls, *, overwrite: bool = True, tx: Transaction | None = None) -> str:
        """Apply this materialized view to the database (v0.32.0) and return the statement applied.

        Sends :meth:`view_ddl` on the model's connection (the ``using()`` block's, else
        ``SurrealConfigDict(connection=…)``, else ``"default"``). SurrealDB fills the view from the tables its query
        selects from at once, then keeps it up to date as they change; every write of the model raises
        ``TypeError`` — write to those tables instead. Those source tables must exist (``DEFINE TABLE`` them, or
        write a record first): the refusal names a missing one. Safe to call at application start-up: with the
        default ``overwrite=True`` each call recomputes the view from the query, so the database converges onto the
        model.

        ``OVERWRITE`` recomputes the view and drops the events, fields and indexes defined on its table: run
        :meth:`define_events` **after** ``define_view()``. ``overwrite=False`` (``IF NOT EXISTS``) leaves an existing
        view as it is, whatever its query.

        **The clauses the model declares win; the others are kept (v0.34.0).** Over a view that exists, the statement
        writes the model's query and the comment, change feed and permissions it declares (``comment``,
        ``changefeed``, ``permissions``; ``permissions={}`` writes ``PERMISSIONS NONE``), and re-renders the others
        from the stored definition — its ``DROP``, ``SCHEMAFULL``, comment, change feed and permissions —, as
        :meth:`~surreal_orm_lite.edge.BaseSurrealEdge.define_relation` does for a relation table. Permissions set by
        hand on a view are no longer reset to ``NONE``. A stored value the ORM cannot carry (a comment holding a NUL, a
        rule that is not one condition) refuses the definition before any DDL, as an unreadable definition does. Over
        an ordinary table, or no table, the statement is :meth:`view_ddl`'s.

        On SurrealDB 2.x and the embedded engine, a grouped view is refused before any DDL when its projection holds
        an element those engines compute once per source record instead of keeping it up to date —
        ``math::stddev()``/``math::variance()``, an expression around an aggregate (``math::sum(amount) / count()``),
        a field outside ``GROUP BY`` and outside an aggregate, a ``GROUP BY`` on an alias: the view would hold a wrong
        value or one group, or every write to its source table would be refused. SurrealDB 3.x keeps such a view up
        to date (or refuses a field outside ``GROUP BY`` itself). The line is read from ``client.version()`` only when
        the query holds such an element; what a reading of the text cannot see (a sub-select, a graph path, a
        backquoted field, a field's type) is left to the server.

        Before the DDL, a table guard reads ``INFO FOR DB`` once (and, for an ordinary table, ``SELECT id … LIMIT
        1``), on committed state, outside any transaction: the view never replaces an ordinary table that holds
        records — ``OVERWRITE`` would delete them —, an empty ordinary table (one an event or a 2.x live query
        created first) becomes the view, and ``overwrite=False`` refuses an ordinary table, which ``IF NOT EXISTS``
        would leave as it is. The guard is a check, then the DDL, not a lock: a record another process writes in
        between is not seen.

        The query is written into the DDL as declared: a view's query is trusted application code, never user
        input. The check made when the class was defined catches mistakes — unbalanced brackets, a comment that
        would swallow the parenthesis the ORM appends, a second statement where one SELECT is expected — and is not
        an injection defence. A refusal names the view's table and keeps the server's reason (``Can't apply view
        definition: 'order_stats' -> The table 'orders' does not exist``), never the statement. When the statement
        writes ``PERMISSIONS`` — declared, or kept from the stored view —, a reason that quotes the statement is left
        out (``… -> the server's message quotes the statement, so it is left out``; the server's error stays the
        exception's ``__context__``), so a permission rule is never quoted. Applying needs a session allowed to define
        (a system user such as root, or a namespace or database ``OWNER``/``EDITOR``).

        Args:
            overwrite: see :meth:`view_ddl`.
            tx: optional transaction the statement is applied with; the guard reads before anything is queued.

        Raises:
            TypeError: the model is not a materialized view; *overwrite* is not a ``bool`` — before any request.
            SurrealDbError: *tx* belongs to another connection — before any request; the connection runs SurrealDB
                2.x or the embedded engine and the grouped projection holds an element they compute once per source
                record — before any request but ``version()``; the table exists, is not a view and holds records, or
                ``overwrite=False`` meets an ordinary table, or its definition cannot be read or carried — before any
                DDL; the server refused the statement (``Can't apply view definition: …``). In a buffered transaction
                (*tx* over HTTP, on SurrealDB 2.x or the embedded engine) the statement is only queued: a refusal comes
                back when the block commits, as the transaction's own error, never as ``SurrealDbAuthenticationError``.
            SurrealDbAuthenticationError: the session may not read the database's definitions or define the view.

        Example:
            >>> await OrderStats.define_view()
            'DEFINE TABLE OVERWRITE `order_stats` AS (SELECT status, count() AS total FROM orders GROUP BY status);'
        """
        query = cls._require_view("define_view()")
        statement = cls.view_ddl(overwrite=overwrite)
        table = cls.get_table_name()
        manager = cls._connection_manager()
        # Cheap even inside a transaction: get_client() returns the already-connected client.
        client = await manager.get_client()
        await ensure_view_query_supported(client, query, model=cls.__name__, embedded=manager.is_embedded())
        tables = await read_table_definitions(client, table, kind="definition")
        existing = table_kind(tables, table)
        # A statement writing PERMISSIONS — declared (permissions={} included) or carried — is refused without quoting
        # it: its rules may hold secrets. Decided from the clauses, never from the statement's text.
        redact = cls.model_config.get("permissions") is not None
        if existing == "view" and overwrite:
            state = parse_define_table(tables[table])
            kept = view_statement_keeping(table, query, cls._declared_table_clauses(), state)
            if kept is None:
                raise SurrealDbError(view_table_refused("G3", cls.__name__, table))
            statement = kept
            redact = redact or table_permissions_text(state.permissions) is not None
        elif existing is not None and existing != "view":
            if not overwrite:
                raise SurrealDbError(view_table_refused("G4" if existing == "table" else "G3", cls.__name__, table))
            if await table_holds_records(client, table, kind="definition"):
                raise SurrealDbError(view_table_refused("G1" if existing == "table" else "G3", cls.__name__, table))
        await apply_ddl_statements(
            [statement], client=client, tx=tx, what="view", classify=True, subjects=[repr(table)], redact=redact
        )
        return statement

    @classmethod
    @_cache.invalidates("cls", records=False)
    async def remove_view(cls, *, missing_ok: bool = True, tx: Transaction | None = None) -> str:
        """Remove this materialized view from the database (v0.32.0) and return the statement applied.

        Sends ``REMOVE TABLE [IF EXISTS] `<table>`;`` on the model's connection: the view, its records and the
        events defined on it are removed; the tables it selects from are left as they are. Before it, a table guard
        reads ``INFO FOR DB`` once, on committed state, outside any transaction: ``remove_view()`` removes views only,
        never an ordinary table (removing one would delete its records, fields, indexes and events).

        **Remove the views that read another view first.** While a view reads this one, SurrealDB 3.x refuses the
        removal itself (``Can't apply view removal: '<table>' -> … Cannot delete table …``, the server's reason
        whole). SurrealDB 2.x and the embedded engine would remove it and turn every view that reads it into an
        ordinary table that keeps its last records and no longer updates: on them ``remove_view()`` raises before any
        DDL, naming those views. They are found in the same ``INFO FOR DB``, through the plain ``FROM`` targets of
        their queries only (a view reading the table through a graph path or a sub-select is left to the server), and
        the line is read from ``client.version()`` only when one is found.

        A chain of views can be removed in one buffered transaction (SurrealDB 2.x, HTTP, the embedded engine), outer
        view first (v0.32.1): a view whose removal the same *tx* has already queued with ``remove_view()`` — the last
        statement of the block naming it — is not counted, though the committed ``INFO FOR DB`` still lists it. It is
        counted again when the block names it after that removal (a ``define_view()`` of it), when it is removed in
        another transaction or by a ``tx.add("REMOVE TABLE …")`` written by hand. On SurrealDB 3.x the server decides,
        as before.

        Args:
            missing_ok: ``True`` (default) emits ``REMOVE TABLE IF EXISTS …``, so a missing view is not an error;
                ``False`` raises ``SurrealDbNotFoundError`` for it.
            tx: optional transaction the statement is applied with; the guard reads before anything is queued.

        Raises:
            TypeError: the model is not a materialized view; *missing_ok* is not a ``bool`` — before any request.
            SurrealDbNotFoundError: ``missing_ok=False`` and the table does not exist.
            SurrealDbAuthenticationError: the session may not read the database's definitions or remove the view.
            SurrealDbError: *tx* belongs to another connection — before any request; the table is not a view, or its
                definition cannot be read — before any DDL; other views read it and the connection runs SurrealDB 2.x
                or the embedded engine — before any request but ``version()``; any other refusal (``Can't apply view
                removal: …``), such as SurrealDB 3.x refusing to remove a view another view reads. In a buffered
                transaction (*tx* over HTTP, on SurrealDB 2.x or the embedded engine) the statement is only queued: a
                refusal comes back when the block commits, as the transaction's own ``SurrealDbError``, never as
                ``SurrealDbNotFoundError`` or ``SurrealDbAuthenticationError`` — ``missing_ok=False`` included.

        Example:
            >>> await OrderStats.remove_view()
            'REMOVE TABLE IF EXISTS `order_stats`;'
        """
        cls._require_view("remove_view()")
        table = cls.get_table_name()
        statement = remove_view_statement(table, missing_ok)
        manager = cls._connection_manager()
        client = await manager.get_client()
        tables = await read_table_definitions(client, table, kind="removal")
        existing = table_kind(tables, table)
        if existing == "table":
            raise SurrealDbError(view_table_refused("G2", cls.__name__, table))
        if existing == "unreadable":
            raise SurrealDbError(view_table_refused("G3", cls.__name__, table, removal=True))
        if existing == "view":
            dependents = dependent_views(tables, table)
            if isinstance(tx, BufferedTransaction):
                # Issue #286: the views this block has already queued for removal are gone when it commits.
                dependents = dependents_not_removed(dependents, tx.statements)
            await ensure_view_removable(client, table, dependents, model=cls.__name__, embedded=manager.is_embedded())
        await apply_ddl_statements(
            [statement],
            client=client,
            tx=tx,
            what="view",
            kind="removal",
            classify=True,
            subjects=[repr(table)],
            redact=False,
        )
        return statement

    # ==================== Model table DDL (v0.34.0) ====================

    @classmethod
    def _declared_table_clauses(cls) -> TableClauses:
        """The table clauses the model declares, normalised (v0.34.0): :meth:`get_schema_mode`, the ``comment`` key,
        :meth:`get_changefeed` and the ``permissions`` key as ``schema.permissions_rules()`` normalises it (the four
        operations), each ``None`` when not declared. The keys were checked when the class was defined."""
        mode = cls.get_schema_mode()
        permissions = cls.model_config.get("permissions")
        return TableClauses(
            schema_mode=None if mode is None else mode.value,
            comment=comment_text(cls.model_config.get("comment"), model=cls),
            changefeed=cls.get_changefeed(),
            permissions=None if permissions is None else permissions_rules(permissions, model=cls),
        )

    @classmethod
    def _table_head(cls) -> str:
        """The type clause of the model's table statement (v0.34.0): ``TYPE ANY`` for ``TableType.ANY``, ``TYPE
        NORMAL`` for ``NORMAL``, ``USER``, ``STREAM`` and ``HASH``. ``BaseSurrealEdge`` writes its ``TYPE RELATION``
        clause instead."""
        return "TYPE ANY" if cls.get_table_type() is TableType.ANY else "TYPE NORMAL"

    @classmethod
    def _guarded_table_statement(
        cls,
        tables: Mapping[str, Any],
        statement: str,
        *,
        overwrite: bool,
        clauses: TableClauses,
        method: Literal["define_table", "define_access"],
    ) -> tuple[str, TableState | None]:
        """The table guard of :meth:`_define_table` (v0.34.0): the table statement to apply over what *tables* (``INFO
        FOR DB``'s map) holds, and the stored definition (``None`` for a new table). Pure.

        A new table, or ``overwrite=False``: *statement* (``table_ddl()``'s first). A table that exists with
        ``overwrite=True``: ``schema.table_statement_keeping()`` of the model's type clause and *clauses*.
        ``BaseSurrealEdge`` applies ``define_relation()``'s guard instead (RG1–RG3).

        Raises:
            SurrealDbError: TG1 the table is a materialized view; TG2 its definition cannot be read, or a carried
                clause fails its check; TG3 it is a relation table — each naming *method*.
        """
        name, table = cls.__name__, cls.get_table_name()
        existing = table_kind(tables, table)
        if existing == "view":
            raise SurrealDbError(table_refused("TG1", name, table, method=method))
        if existing == "unreadable":
            raise SurrealDbError(table_refused("TG2", name, table, method=method))
        if existing is None:
            return statement, None
        state = parse_define_table(tables[table])
        if state.table_type == "relation":
            raise SurrealDbError(table_refused("TG3", name, table, method=method))
        if not overwrite:
            return statement, state
        kept = table_statement_keeping(table, cls._table_head(), clauses, state)
        if kept is None:
            raise SurrealDbError(table_refused("TG2", name, table, method=method))
        return kept, state

    @classmethod
    def _table_columns(cls) -> tuple[Column, ...]:
        """The columns the model's table DDL defines (v0.34.0): ``model_ddl.model_columns()`` of the model — every field
        but ``id`` and an edge's endpoints, under its column (an alias), its computed fields' expressions, its
        ``flexible_fields`` and its ``server_fields``.

        Raises:
            ValueError: a ``FLEXIBLE`` request on a kind without an object; a computed field's expression that is not
                SurrealQL the ORM can embed; ``server_fields`` names a field the model does not declare. Before them, a
                model a forward reference left incomplete at its ``class`` statement is completed, and its vector
                checks may refuse it (issue #327, ``_complete_pending_checks()``).
        """
        cls._complete_pending_checks()
        computed = cls.get_computed_fields()
        endpoints = {cls.to_py_field(column) for column in cls._endpoint_columns()}
        flexible = cls.model_config.get("flexible_fields")
        return model_columns(
            cls,
            columns=cls.get_field_aliases(),
            computed=computed,
            # Checked at the class statement: a list or tuple of field names, or None.
            flexible=tuple(flexible) if isinstance(flexible, (list, tuple)) else (),
            exclude={"id", *endpoints},
            server=cls.get_server_fields() - computed.keys(),
        )

    @classmethod
    def _table_ddl(cls, overwrite: bool, clauses: TableClauses) -> list[str]:
        """The statements of :meth:`table_ddl` with the table clauses *clauses* (v0.34.0): a view model's view
        statement; else the table statement (:meth:`_table_head` and *clauses*), then one ``DEFINE FIELD`` per column,
        ``FLEXIBLE`` following *clauses*' schema mode. Pure.

        Raises:
            TypeError: *overwrite* is not a ``bool``; a ``TableType.USER`` model with ``extra="allow"`` (UX1); then,
                whatever *clauses*' schema mode, an auth model (``AuthenticatedUserMixin``) with a field SIGNUP writes
                that ``Field(exclude=True)`` keeps out of ``model_dump()`` (SG1, #296, #299).
            ValueError: see :meth:`_table_columns`.
        """
        cls._complete_pending_checks()
        if cls._is_view():
            return [cls.view_ddl(overwrite=overwrite)]
        table = cls.get_table_name()
        statement = table_statement(table, cls._table_head(), clauses, overwrite)
        if cls.get_table_type() is TableType.USER and cls.model_config.get("extra") == "allow":
            raise TypeError(user_extra_refused(cls.__name__))
        schemafull = clauses.schema_mode == SchemaMode.SCHEMAFULL.value
        fields = [field_statement(table, column, overwrite=overwrite, schemafull=schemafull) for column in cls._table_columns()]
        # SG1 (#296, #299, #310) on an auth model, after the other refusals, whatever the schema mode: SIGNUP writes a
        # field model_dump() leaves out, which update() and upsert() would drop and a SCHEMAFULL table would refuse
        # (3.x) or drop (2.x) — checked here, as UX1 is, so that table_ddl() and define_table() refuse the model
        # access_ddl(), define_access(), signup(), signin(), authenticate(), refresh(), update() and upsert() refuse.
        cls._reject_signup_excluded()
        return [statement, *fields]

    @classmethod
    def table_ddl(cls, *, overwrite: bool = True) -> list[str]:
        """The ``DEFINE TABLE`` and ``DEFINE FIELD`` statements of this model's table (v0.34.0) — pure, the same text
        every time.

        Builds the SurrealQL without touching the database (no connection needed), so it can be printed, diffed or fed
        into a migration. A view model: ``[view_ddl(overwrite=…)]``. An edge model: its relation statement
        (:meth:`~surreal_orm_lite.edge.BaseSurrealEdge.relation_ddl`), then its data fields (never ``in``/``out``,
        which SurrealDB defines from the relation). Any other model: ``DEFINE TABLE {OVERWRITE | IF NOT EXISTS}
        `<table>` TYPE NORMAL|ANY`` (``TYPE ANY`` for ``TableType.ANY``) with the clauses it declares — schema mode
        (:meth:`get_schema_mode`), ``COMMENT``, ``CHANGEFEED``, ``PERMISSIONS`` —, then one ``DEFINE FIELD {OVERWRITE |
        IF NOT EXISTS}`` per column, parents before children: every field but ``id``, under its column (an alias),
        its sub-model's fields (``address.city``, ``subs.*.city``), the items of an untyped list (``bag.*``, kind
        ``any``) and the Pydantic computed fields.

        Each column's ``TYPE`` comes from its annotation (README section 35, "Field types"; anything else is
        ``any``), ``option<…>`` when it admits ``None``. A constant default of a column that is not optional is its
        ``DEFAULT``; a ``server_fields`` column without one — a ``default_factory``, or no default — gets none, so a
        create that leaves it out is refused until the database gives the column a ``DEFAULT`` or ``VALUE``. A computed
        field is written ``TYPE option<…> VALUE <expression>`` (``define_table()`` writes ``COMPUTED`` over a stored
        ``COMPUTED`` definition).

        Only what the model declares: applied by hand, ``OVERWRITE`` resets every clause it does not write;
        ``define_table()`` keeps them. ``FLEXIBLE`` (written after ``TYPE``) follows the declared mode — on a
        ``SCHEMAFULL`` model, the columns holding a free-form object (a ``dict``, a record model, a sub-model with
        ``extra="allow"``) and those of ``flexible_fields``; none when the model declares no mode. On SurrealDB 2.x
        ``define_table()`` also writes it on the columns that hold ``any`` and on the lists of sub-models holding a
        ``FLEXIBLE`` column. On a new table, ``"\\n".join(Model.table_ddl())`` is what ``define_table()`` returns,
        except on SurrealDB 2.x where ``define_table()`` adds ``FLEXIBLE`` to those columns.

        Names are written in backticks; literal kinds and defaults through the ORM's closed SurrealQL encoder; a
        computed field's expression, a permissions rule and the comment are trusted application code, checked against
        mistakes (balanced brackets, terminated literals, no comment marker), not an injection defence.

        Args:
            overwrite: ``True`` (default) emits ``OVERWRITE`` in each statement, which redefines what exists.
                ``False`` emits ``IF NOT EXISTS``, which leaves an existing table or field as it is.

        Raises:
            TypeError: *overwrite* is not a ``bool``; a ``TableType.USER`` model with ``extra="allow"`` (its table is
                ``SCHEMAFULL``, which refuses or drops the fields the model does not declare); an auth model
                (``AuthenticatedUserMixin``), whatever its schema mode, with a field SIGNUP writes that
                ``Field(exclude=True)`` keeps out of ``model_dump()`` (``password: str = Field(exclude=True)``):
                ``update()`` and ``upsert()`` replace the record with what ``model_dump()`` writes, so they would drop
                the password hash, failing every later signin, or be refused by a required column, and a
                ``SCHEMAFULL`` table would not define the field — ``access_ddl()``, ``define_access()``, ``signup()``
                and ``signin()`` refuse the model too; remove ``exclude=True`` and pass ``exclude=`` to
                ``model_dump()`` where you serialise the model.
            ValueError: a ``FLEXIBLE`` request on a kind without an object; a computed field's expression that is not
                SurrealQL the ORM can embed; the refusals of a vector field declared through a forward reference, the
                ``class`` statement's, checked once the name resolves (issue #327, :meth:`get_indexes`).

        Example:
            >>> print("\\n".join(Person.table_ddl()))
            DEFINE TABLE OVERWRITE `person` TYPE NORMAL SCHEMAFULL COMMENT 'People';
            DEFINE FIELD OVERWRITE `name` ON `person` TYPE string;
            DEFINE FIELD OVERWRITE `age` ON `person` TYPE int DEFAULT 18;
        """
        return cls._table_ddl(overwrite, cls._declared_table_clauses())

    @classmethod
    async def _define_table(
        cls,
        *,
        overwrite: bool,
        tx: Transaction | None,
        method: Literal["define_table", "define_access"],
        clauses: TableClauses,
    ) -> list[str]:
        """Apply the model's table and field definitions with the table clauses *clauses* and return the statements
        applied — or queued, with a buffered *tx* — table first (v0.34.0): the one applier of the model table DDL,
        behind :meth:`define_table` (the declared clauses) and ``define_access()`` of a model whose schema mode is
        ``SCHEMAFULL`` (its own). *method* names the caller in the transaction check, TG1–TG4 and RG1–RG3.

        In order, each step before any later request: the transaction check; a view model applies
        :meth:`define_view` (its own guards) and returns its statement; the pure statements (E1, UX1, FX1, CV1, SG1);
        ``INFO FOR DB`` and the table guard (:meth:`_guarded_table_statement`) — for a node model TG1 a view, TG2 a
        definition the parser cannot read, TG3 a relation table, and, for a table that exists with ``overwrite=True``,
        TG2 a carried table clause that fails its check; for an edge model ``define_relation()``'s RG1–RG3 —; for a
        table that exists with ``overwrite=True``, ``INFO FOR TABLE``; when the table is ``SCHEMAFULL`` once its
        statement is applied and a column holds ``any`` or is a list of sub-models holding a ``FLEXIBLE`` column
        (``flexible_items``), the line (``client.version()``, once: before SurrealDB 3.x those columns are written
        ``FLEXIBLE``); the field statements, carried over the stored fields (TG4); then the DDL, one statement per
        call, the table's first — an edge's relation statement, then its data fields, never ``in``/``out``.
        """
        check_transaction(cls, tx, f"{cls.__name__}.{method}()")
        if cls._is_view():
            return [await cls.define_view(overwrite=overwrite, tx=tx)]
        statements = cls._table_ddl(overwrite, clauses)
        columns = cls._table_columns()
        name = cls.__name__
        table = cls.get_table_name()
        # Cheap even inside a transaction: get_client() returns the already-connected client.
        client = await cls._connection_manager().get_client()
        tables = await read_table_definitions(client, table, kind="definition", what="table")
        table_statement, state = cls._guarded_table_statement(
            tables, statements[0], overwrite=overwrite, clauses=clauses, method=method
        )
        stored: Mapping[tuple[str, ...], FieldState | None] = {}
        if state is not None and overwrite:
            stored = await read_table_fields(client, table, kind="definition")
        # The mode the table has once its statement is applied: IF NOT EXISTS leaves a table that exists as it is.
        declared, kept_mode = clauses.schema_mode, None if state is None else state.schema_mode
        mode = (declared or kept_mode) if overwrite else (kept_mode or declared)
        schemafull = mode == SchemaMode.SCHEMAFULL.value
        # On a SCHEMAFULL table, SurrealDB 2.x (not the embedded engine, a 4.0 core since v0.50.0) empties an object or an array held by an ``any`` column unless it is FLEXIBLE, which 3.x refuses there, and
        # drop a FLEXIBLE column's value under an array of objects unless the array is FLEXIBLE too: the line is read
        # once, outside any transaction, and only when such a column or such a list of sub-models exists.
        before_3 = (
            schemafull
            and any(column.holds_any or column.flexible_items for column in columns)
            and _time_travel.line_major(await client.version()) < 3
        )
        field_statements: list[str] = []
        for column in columns:
            if column.path in stored:
                field = stored[column.path]
                statement = (
                    None
                    if field is None
                    else field_statement_keeping(table, column, schemafull=schemafull, stored=field, before_3=before_3)
                )
                if statement is None:
                    raise SurrealDbError(table_refused("TG4", name, table, method=method, field=".".join(column.path)))
            else:
                statement = field_statement(table, column, overwrite=overwrite, schemafull=schemafull, before_3=before_3)
            field_statements.append(statement)
        await apply_ddl_statements([table_statement], client=client, tx=tx, what="table", classify=True, subjects=[repr(table)])
        await apply_ddl_statements(
            field_statements,
            client=client,
            tx=tx,
            what="field",
            classify=True,
            subjects=[f"{'.'.join(column.path)!r} on table {table!r}" for column in columns],
        )
        return [table_statement, *field_statements]

    @classmethod
    @_cache.invalidates("cls", records=False)
    async def define_table(cls, *, overwrite: bool = True, tx: Transaction | None = None) -> str:
        """Apply this model's table and field definitions (v0.34.0; the full SurrealDB-ORM's method) and return the
        statements applied — or queued, with a buffered transaction — table first, joined with ``"\\n"`` (the full
        ORM's return).

        On the model's connection (the ``using()`` block's, else ``SurrealConfigDict(connection=…)``, else
        ``"default"``), sends ``INFO FOR DB`` once and, for a table that exists, ``INFO FOR TABLE`` once — committed
        state, outside any transaction —, ``client.version()`` once when ``FLEXIBLE`` depends on the line (below), then
        one statement per call: the ``DEFINE TABLE`` statement, then one ``DEFINE FIELD`` per column
        (:meth:`table_ddl`), parents before children. On a new table it sends
        :meth:`table_ddl`'s statements, and ``"\\n".join(Model.table_ddl())`` is what it returns (on SurrealDB 2.x and
        the embedded engine it may add ``FLEXIBLE``, below). Safe to call at application start-up: each call converges
        the table onto the model.

        **What the model declares wins; the rest is kept.** On a table that exists, the statements write the model's
        type clause (``TYPE NORMAL`` or ``TYPE ANY``), the clauses it declares — schema mode, comment, change feed,
        permissions — and each column's ``TYPE``, ``FLEXIBLE``, constant ``DEFAULT`` and computed ``VALUE``; every
        other clause is re-rendered from the stored definitions: the table's ``DROP``, ``SCHEMAFULL``, comment, change
        feed and permissions, and each field's ``REFERENCE``, ``DEFAULT``/``VALUE`` (when the model writes none),
        ``READONLY``, ``ASSERT``, permissions and comment. A stored ``COMPUTED`` field (SurrealDB 3.x) stays
        ``COMPUTED``, with the model's expression: ``VALUE`` would leave the stored records without the field until
        their next write. A ``server_fields`` column keeps the database's ``DEFAULT``, ``VALUE`` or ``COMPUTED``; the
        model's constant default is its ``DEFAULT`` only where the database has none. A ``server_fields`` column that
        is not nullable and has no constant default (a ``default_factory``, or a required field) gets no ``DEFAULT``
        on a new column, so every create — a ``save()`` that creates the record, ``objects().bulk_create()``,
        ``signup()``, each leaving the column out — is refused until the database gives it a ``DEFAULT`` or
        ``VALUE``, which ``define_table()`` then keeps. Nothing is removed: the table keeps its records, the fields
        and clauses the model does not declare, its indexes, events, the views that read it, its live queries and its
        change-feed history; each call on a table with a change feed adds one ``define_table`` entry to it, which
        ``changes()`` skips. ``overwrite=False`` sends ``IF NOT EXISTS`` statements: a missing table or field is
        defined, an existing one left as it is.

        **Records already in the table are not checked**: SurrealDB checks a record at its next write, which a new
        kind or ``SCHEMAFULL`` may then refuse. On a ``SCHEMAFULL`` table, a write naming a field the table does not
        define (``merge()`` with a key the model does not declare, ``bulk_update()``, a raw query) is refused on
        SurrealDB 3.x and the field dropped on 2.x and the embedded engine: declare the field on the model.

        ``FLEXIBLE`` (written after ``TYPE``) only when the table is ``SCHEMAFULL`` once the statement is applied — the
        declared mode, else the stored one (with ``overwrite=False``, the stored one first) —: on the columns holding a
        free-form object (a ``dict``, a record model, a sub-model with ``extra="allow"``), those of
        ``flexible_fields``, those stored ``FLEXIBLE`` whose kind holds an object, and, on SurrealDB 2.x and the
        embedded engine, those holding ``any`` — an ``Any``, an untyped ``list`` or ``set`` and its item definition
        (``bag.*``), at any depth —, whose objects and arrays those engines would otherwise empty, and each list of
        sub-models (``list[M]``, ``list[M] | None``, at any depth) holding such a column or a free-form object, whose
        value those engines would otherwise drop from every item (the list's typed columns are still checked).
        SurrealDB 3.x keeps those values without it and refuses ``FLEXIBLE`` on an ``any`` column, so the line is read
        from ``client.version()`` — once, outside any transaction, and only when the table is ``SCHEMAFULL`` and a
        column holds ``any`` or is such a list; a version that cannot be read counts as 3.x.

        A view model applies :meth:`define_view` (its guards included) and returns its statement. An edge model
        applies its relation statement — the table guard of ``define_relation()``, naming ``define_table()`` — then
        its data fields, never ``in``/``out``, which SurrealDB defines from the relation.

        Before any DDL the guard refuses (nothing is sent but the reads): a materialized view (an ordinary table
        statement would drop its query); a relation table (``TYPE RELATION``: its constraint would be dropped and every
        edge refused); a table or field definition the ORM cannot read back, or a stored value that fails its check (it
        could not keep the clauses the model does not declare). The guard is a check, then the DDL, not a lock: a
        clause another process changes in between is overwritten with the value read.

        With *tx* the reads still see committed state before anything is queued, and the statements join the
        transaction: applied at once in an interactive one (WebSocket, SurrealDB 3.x), at commit in a buffered one
        (HTTP, SurrealDB 2.x, the embedded engine) — where a refusal comes back as the transaction's own error. A
        block that raises applies nothing. **Limit:** a definition of the same table or field queued earlier in the
        block is not seen, and is replaced at commit by the statement built from the committed definitions — apply
        it before the block. Without *tx*, a refused statement stops the rest and those before it stay applied.

        Names are written in backticks; kinds come from the annotations; literal kinds and defaults go through the
        ORM's closed SurrealQL encoder; computed expressions, permission rules and comments are trusted application
        code, checked against mistakes, not an injection defence. A refusal names the table or the field, never the
        statement, which may carry permission rules: ``Can't apply field definition: 'age' on table 'person' ->
        <reason>``. Applying needs a session allowed to read the definitions and to define (a system user such as
        root, or a namespace or database ``OWNER``/``EDITOR``).

        Args:
            overwrite: ``True`` (default) redefines the table and its columns, keeping what the model does not
                declare. ``False`` emits ``IF NOT EXISTS`` statements, which leave an existing table or field as it
                is.
            tx: optional transaction the statements are applied with; the reads happen before anything is queued.

        Returns:
            The statements applied (or queued), table first, joined with ``"\\n"``.

        Raises:
            TypeError: *overwrite* is not a ``bool``; a ``TableType.USER`` model with ``extra="allow"``; an auth model
                with a field SIGNUP writes that ``Field(exclude=True)`` keeps out of ``model_dump()``, whatever its
                schema mode (see :meth:`table_ddl`) — before any request.
            ValueError: a ``FLEXIBLE`` request on a kind without an object; a computed field's expression that is not
                SurrealQL the ORM can embed; the refusals of a vector field declared through a forward reference
                (:meth:`table_ddl`) — before any request.
            SurrealDbError: *tx* belongs to another connection — before any request; the table is a materialized view
                or a relation table, or a table or field definition cannot be read back or carried — before any DDL;
                the server refused a statement (``Can't apply table definition: …``, ``Can't apply field definition:
                …``).
            SurrealDbAuthenticationError: the session may not read the definitions or define the table.

        Example:
            >>> print(await Person.define_table())
            DEFINE TABLE OVERWRITE `person` TYPE NORMAL SCHEMAFULL COMMENT 'People';
            DEFINE FIELD OVERWRITE `name` ON `person` TYPE string;
            DEFINE FIELD OVERWRITE `age` ON `person` TYPE int DEFAULT 18;
        """
        statements = await cls._define_table(
            overwrite=overwrite, tx=tx, method="define_table", clauses=cls._declared_table_clauses()
        )
        return "\n".join(statements)

    # ==================== Field aliases & server-owned fields (v0.18.0) ====================

    @classmethod
    def _implicit_aliases(cls) -> dict[str, str]:
        """Return the column renames the model class itself implies, ``{python_name: column}``.

        Empty on a node. An edge model maps its ``in_`` field to the ``in`` column (v0.22.0):
        ``in`` is a Python keyword, so the field cannot carry that name, and a
        ``Field(alias="in")`` would make every ``Edge(in_=…)`` call a type-checker error. The
        entries go through :meth:`_alias_maps` exactly like a ``Field(alias=…)``.
        """
        return {}

    @classmethod
    def _alias_maps(cls) -> tuple[dict[str, str], dict[str, str]]:
        """Return this model's ``(python → column, column → python)`` alias maps, cached.

        Built from :meth:`_implicit_aliases` (``in_ → in`` on an edge model, v0.22.0) and then
        ``FieldInfo.alias``. A separate ``validation_alias`` / ``serialization_alias`` — and in
        particular an ``AliasPath``/``AliasChoices`` — does not describe a column *rename*,
        which is the whole contract here, so those are deliberately left to Pydantic and never
        enter this map. Both sources pass the same ambiguity check, so a user field aliased to
        an implied column (``in``) is refused like any other collision.

        Never overridden: the implied entries are read through the hook, so the per-class cache
        holds the complete map whichever class method builds it first.
        """
        cached = _ALIAS_MAPS.get(cls)
        if cached is None:
            forward = {
                **cls._implicit_aliases(),
                **{name: info.alias for name, info in cls.model_fields.items() if info.alias},
            }
            cls._reject_ambiguous_aliases(forward)
            cached = (forward, {column: name for name, column in forward.items()})
            _ALIAS_MAPS[cls] = cached
        return cached

    @classmethod
    def _read_kinds(cls) -> dict[str, str]:
        """Return the read kind of each top-level ``timedelta``/``Duration``/geometry field, cached per class.

        ``{"ttl": "timedelta", "grace": "duration", "location": "geometry"}``, keyed by the Python
        field name **and** by its column when the field is aliased: :meth:`set_data` receives rows
        keyed by column and calls keyed by name. The columns are those of :meth:`_alias_maps`, read
        without its ambiguity check so that a read never raises here. Only a field annotated exactly
        ``timedelta`` or ``Duration`` (through ``Annotated`` and ``X | None``, v0.23.0) or a geometry
        field (v0.24.0, see ``_read_kind``) has a kind; a model without one gets ``{}``, and the read
        rules are then no-ops. Cached once Pydantic has completed the class, like the alias maps;
        never mutate the returned dict.
        """
        cached = _READ_KINDS.get(cls)
        if cached is not None:
            return cached
        implicit = cls._implicit_aliases()
        kinds: dict[str, str] = {}
        for name, info in cls.model_fields.items():
            kind = _read_kind(info.annotation)
            if kind is None:
                continue
            kinds[name] = kind
            column = info.alias or implicit.get(name)
            if column:
                kinds[column] = kind
        if cls.__pydantic_complete__:
            _READ_KINDS[cls] = kinds
        return kinds

    @classmethod
    def _filter_types(cls) -> dict[str, tuple[str, type]]:
        """Return the rich field of each column a ``str`` filter value is read as, cached per class (#220).

        ``{"at": ("at", datetime), "happened": ("when_", datetime)}``: keyed by the column a filter compiles against
        (``QuerySet._column``), each with its Python name (for the error message) and its type, a top-level field
        declared ``datetime``, ``date``, ``timedelta``, ``Decimal``, ``UUID`` or ``Duration`` (``Optional`` and
        ``Annotated`` stripped, :func:`~surreal_orm_lite.utils.rich_filter_type`). The record id column is never in
        it: a lookup on ``id`` compares record ids. A model without such a field gets ``{}``. Cached once Pydantic
        has completed the class, like :meth:`_read_kinds`; never mutate the returned dict.
        """
        cached = _FILTER_TYPES.get(cls)
        if cached is not None:
            return cached
        forward = cls._alias_maps()[0]
        types: dict[str, tuple[str, type]] = {}
        for name, info in cls.model_fields.items():
            kind = rich_filter_type(info.annotation)
            column = forward.get(name, name)
            if kind is None or column == "id":
                continue
            types[column] = (name, kind)
        if cls.__pydantic_complete__:
            _FILTER_TYPES[cls] = types
        return types

    @classmethod
    def _write_types(cls) -> dict[str, tuple[str, TypeAdapter[Any]]]:
        """Return the rich fields a ``str`` keyword write is validated as, by Python name, cached per class (#221).

        ``{"at": ("datetime", TypeAdapter(datetime)), "slot": ("Range", TypeAdapter(Range[int]))}``: each top-level
        field but ``id`` declared with a type of :func:`~surreal_orm_lite.utils.rich_write_type` (``datetime``,
        ``date``, ``timedelta``, ``Decimal``, ``UUID``, ``Duration`` or ``Range[T]``, ``Optional`` and ``Annotated``
        stripped), with the type's name for the error message and an adapter of that type alone: never the whole
        model, nor the field's own constraints or validators. A type Pydantic cannot build an adapter for is left out.
        A model without such a field gets ``{}``. Cached once Pydantic has completed the class, like
        :meth:`_filter_types`; never mutate the returned dict.
        """
        cached = _WRITE_TYPES.get(cls)
        if cached is not None:
            return cached
        types: dict[str, tuple[str, TypeAdapter[Any]]] = {}
        for name, info in cls.model_fields.items():
            kind = rich_write_type(info.annotation)
            if kind is None or name == "id":
                continue
            try:
                adapter: TypeAdapter[Any] = TypeAdapter(kind)
            except Exception:
                continue
            types[name] = (getattr(kind, "__name__", None) or str(kind), adapter)
        if cls.__pydantic_complete__:
            _WRITE_TYPES[cls] = types
        return types

    @classmethod
    def _typed_keywords(cls, data: Mapping[str, Any], context: str) -> dict[str, Any]:
        """*data*, a keyword write, with each ``str`` given for a rich field validated as that field's type (#221).

        A key naming a field of :meth:`_write_types`, by its Python name or by its column, whose value is a ``str``
        gets the value Pydantic reads from it as the bare type: ISO 8601 text or a Unix time for a ``datetime``, an
        ISO date for a ``date``, ISO 8601 (``"PT1H"``) or ``"HH:MM:SS"`` for a ``timedelta``, SurrealQL duration text
        (``"1h30m"``) for a ``Duration``, a finite number for a ``Decimal``, a hexadecimal uuid for a ``UUID`` and the
        SurrealQL range text (``"1..5"``) for a ``Range[T]``. Every other value is kept, the very object: ``None``, a
        value that is no ``str`` (a ``float`` on a ``Decimal`` field stays a float), a ``SurrealFunc``, a sub-model
        ``dict`` (#218) and any key of another field or of no field. Before #221 such a string was stored as a
        string, which a native filter no longer matched (#220) and a read could fail to load.

        Raises:
            ValueError: a ``str`` the field's type cannot read, naming *context* (``"merge()"``…), the field (its
                Python name) and the type, before anything is sent.
        """
        typed = dict(data)
        types = cls._write_types()
        if not types:
            return typed
        for key, value in data.items():
            if not isinstance(value, str):
                continue
            name = cls._field_named(key)
            entry = types.get(name) if name is not None else None
            if entry is None:
                continue
            kind, adapter = entry
            try:
                typed[key] = adapter.validate_python(value)
            except pydantic.ValidationError as exc:
                reason = exc.errors()[0]["msg"]
                raise ValueError(
                    f"{context}: the value {value!r} given for '{name}' is not a valid {kind}: {reason}. Pass a "
                    f"{kind}, or a string a {kind} field reads."
                ) from None
        return typed

    @classmethod
    def _sync_fields(cls) -> dict[str, Any]:
        """Return the fields a write sync validates, by Python name, cached per class (#228, #261).

        ``{"status": Status, "sub": Sub | None, "location": Annotated[GeometryPoint | None, GeoField['point']]…}``:
        every declared field but ``id``, which keeps the native ``RecordID`` a row comes back with, and the top-level
        ``timedelta`` and ``Duration`` fields, which :meth:`_apply_record` converts by their read kind
        (:meth:`_read_kinds`). Before #261 only a field holding a sub-model, a geometry or a ``timedelta`` below the
        top level was validated, and every other one kept the SDK's value even where a read gives another type: an
        enum's ``str`` or ``int``, a ``list`` for a ``tuple`` or a set, a midnight ``datetime`` for a ``date``, the
        SDK's ``Range``, a ``Decimal`` for a ``float`` stored as ``decimal``. Each maps to its full annotation,
        ``Annotated`` constraints included (``FieldInfo.rebuild_annotation()``), plus the field's discriminator.
        :meth:`_apply_record` receives rows keyed by column but translates each key to its Python name first, so the
        map needs no column keys. Cached once Pydantic has completed the class, like :meth:`_read_kinds`; never mutate
        the returned dict.
        """
        cached = _SYNC_FIELDS.get(cls)
        if cached is not None:
            return cached
        fields: dict[str, Any] = {}
        for name, info in cls.model_fields.items():
            if name == "id" or _read_kind(info.annotation) in ("timedelta", "duration"):
                continue
            annotation = info.rebuild_annotation()
            if info.discriminator is not None:
                annotation = _ANNOTATED[annotation, pydantic.Field(discriminator=info.discriminator)]
            fields[name] = annotation
        if cls.__pydantic_complete__:
            _SYNC_FIELDS[cls] = fields
        return fields

    @classmethod
    def _sync_adapter(cls, name: str) -> TypeAdapter[Any] | None:
        """Return the adapter that validates field ``name`` on a write sync, built on first use and cached per class (#228).

        ``TypeAdapter(tuple[<annotation>], config=<the model's config>)``: the 1-tuple puts the
        annotation where a field's annotation sits in the model, so a stdlib dataclass or a
        ``TypedDict`` inherits the model's config as it does in a read, and the config is accepted
        whatever the annotation (Pydantic refuses one for a bare ``BaseModel``). ``None`` when the
        field is not in :meth:`_sync_fields` or the adapter cannot be built; an annotation that
        cannot be resolved may also give an adapter that fails on use, which
        :meth:`_validated_on_sync` treats like a value that does not validate. Never raises.
        """
        adapters = _SYNC_ADAPTERS.get(cls)
        if adapters is None:
            adapters = {}
            if cls.__pydantic_complete__:
                _SYNC_ADAPTERS[cls] = adapters
        if name in adapters:
            return adapters[name]
        annotation = cls._sync_fields().get(name)
        adapter: TypeAdapter[Any] | None = None
        if annotation is not None:
            try:
                adapter = TypeAdapter(_TUPLE[annotation], config=typing.cast(ConfigDict, cls.model_config))
            except Exception:
                adapter = None
        adapters[name] = adapter
        return adapter

    @classmethod
    def _sync_reshaped(cls) -> frozenset[str]:
        """Return the fields the model's own validators may reshape, cached per class (#228).

        A field validated alone (:meth:`_validated_on_sync`) misses the validators and hooks of the
        model that holds it, which a read runs: a ``field_validator`` (or a v1 ``validator``) aimed
        at the field, and a ``model_validator`` (any mode), a v1 ``root_validator`` or a
        ``model_post_init``, which may reshape any field. The result names the fields of the first
        kind, or is ``_ALL_FIELDS`` when one of the second kind, or a ``field_validator("*")``,
        exists. The ORM's and Pydantic's own (``set_data``, ``check_config``, the ``in_``/``out``
        validators of an edge…) do not count (``_is_library_callable``). Read from
        ``__pydantic_decorators__``; anything unexpected there gives ``_ALL_FIELDS``, the safe
        answer. Cached once Pydantic has completed the class, like :meth:`_sync_fields`.
        """
        cached = _SYNC_RESHAPED.get(cls)
        if cached is not None:
            return cached
        reshaped = _ALL_FIELDS
        try:
            decorators = cls.__pydantic_decorators__
            whole: list[Any] = [*decorators.model_validators.values(), *decorators.root_validators.values()]
            per_field: list[Any] = [*decorators.field_validators.values(), *decorators.validators.values()]
            if all(_is_library_callable(d.func) for d in whole) and _is_library_callable(cls.model_post_init):
                names = {field for d in per_field if not _is_library_callable(d.func) for field in d.info.fields}
                reshaped = _ALL_FIELDS if "*" in names else frozenset(names)
        except Exception:
            reshaped = _ALL_FIELDS
        if cls.__pydantic_complete__:
            _SYNC_RESHAPED[cls] = reshaped
        return reshaped

    @classmethod
    def _runs_input_code(cls) -> bool:
        """Whether validating this model may run code of the user's on its input, cached per class (#228).

        :func:`_schema_runs_input_code` of the model's core schema, which holds the validators and
        hooks of its sub-models and of its fields' types too. Every hook that runs code of the user's
        counts, whatever its mode: a pass-through field (``Any``…) hands the input object itself to
        an ``after`` validator or a ``model_post_init``. Such code may change the input in place, so
        the conversion of the SDK's durations below the top level validates a copy first
        (:meth:`_read_nested_timedeltas`). ``True`` while Pydantic has not completed the class (its
        schema is not built yet), and cached only once it has, like :meth:`_sync_fields`.
        """
        cached = _INPUT_CODE.get(cls)
        if cached is not None:
            return cached
        if not cls.__pydantic_complete__:
            return True
        runs = _schema_runs_input_code(cls.__pydantic_core_schema__)
        _INPUT_CODE[cls] = runs
        return runs

    @classmethod
    def _may_refuse_sdk_durations(cls) -> bool:
        """Whether validating this model may refuse an SDK ``Duration`` that :meth:`set_data` does not convert, cached per class (#228).

        :func:`_schema_refuses_sdk_durations` of the model's core schema: ``True`` when it holds a
        ``timedelta`` anywhere but as a top-level field ``set_data`` converts, for instance in a
        sub-model, a dataclass, a ``TypedDict``, ``list[timedelta]`` or ``timedelta | str``. Only
        such a model takes the retry of :meth:`_read_nested_timedeltas`; every other one validates
        as before #228, without a copy. ``True`` while Pydantic has not completed the class, and
        cached only once it has, like :meth:`_runs_input_code`.
        """
        cached = _MAY_REFUSE_DURATIONS.get(cls)
        if cached is not None:
            return cached
        if not cls.__pydantic_complete__:
            return True
        kinds = cls._read_kinds()
        top_level = frozenset(name for name in cls.model_fields if kinds.get(name) == "timedelta")
        refuses = _schema_refuses_sdk_durations(cls.__pydantic_core_schema__, cls, top_level)
        _MAY_REFUSE_DURATIONS[cls] = refuses
        return refuses

    @classmethod
    def _validated_row(cls, record: Mapping[str, Any]) -> Self | None:
        """Return the row validated as a read validates it, or ``None`` when it does not validate (#228).

        ``model_validate`` of the row, as :meth:`from_db` does: the model's own validators run,
        ``set_data`` and ``model_post_init`` included. It validates a deep copy, since ``set_data``
        rewrites the ``id`` in place and a ``mode="before"`` validator may rewrite nested dicts in
        place: the row stays as received. Any exception (a value that does not validate, a
        validator that raises anything else, a model Pydantic cannot complete) gives ``None``.
        """
        try:
            return cls.model_validate(copy.deepcopy(dict(record)))
        except Exception:
            return None

    @classmethod
    def _validated_on_sync(cls, name: str, value: Any) -> Any:
        """Return ``value`` validated against field ``name`` alone, else ``value`` itself (#228).

        The fallback of :meth:`_apply_record` when the whole row does not validate
        (:meth:`_validated_row`). A sub-model's ``dict`` becomes the declared instance, with the
        ORM's durations, ranges and geometries; a stored GeoJSON object in a geometry field becomes
        the ORM's geometry; a ``timedelta`` below the top level reads the SDK's ``Duration``, as in
        a read (``_validated_with_sdk_timedeltas``); and since #261 an enum's value becomes the
        enum, a ``list`` the declared ``tuple`` or set, a midnight ``datetime`` the declared
        ``date``, the SDK's ``Range`` the ORM's and a ``Decimal`` the declared ``float``. That is
        what a read gives unless the model's own validators reshape the field, which a field
        validated alone cannot run: a field in :meth:`_sync_reshaped` gives ``value`` back
        unchanged. So do a value that does not validate, a validator that raises anything else
        and a field without an adapter (see :meth:`_sync_adapter`): never raises. When the model may run code of the user's on its
        input (:meth:`_runs_input_code`), a deep copy of ``value`` is validated, so ``value`` is
        given back as received, never as that code changed it in place.
        """
        reshaped = cls._sync_reshaped()
        if reshaped is _ALL_FIELDS or name in reshaped:
            return value
        adapter = cls._sync_adapter(name)
        if adapter is None:
            return value
        isolate = cls._runs_input_code()
        try:
            received = (copy.deepcopy(value),) if isolate else (value,)
            return _validated_with_sdk_timedeltas(adapter.validate_python, received, isolate)[0]
        except Exception:
            return value

    @classmethod
    def _reject_ambiguous_aliases(cls, forward: Mapping[str, str]) -> None:
        """Raise if the alias map is not a bijection between field names and columns.

        Two shapes make the translation lossy, and both are silent without this check:

        - a column that is also **another field's** name (``pw = Field(alias="hash")`` next to
          a field called ``hash``) — the payload's two keys collapse into one, so one field is
          dropped, and the reverse map sends the column to the wrong attribute;
        - two fields sharing **one column** — same collapse, no survivor worth picking.

        A field aliased to its own name is harmless and allowed.
        """
        stolen = sorted(
            f"{name} -> {column}" for name, column in forward.items() if column != name and column in cls.model_fields
        )
        if stolen:
            raise ValueError(
                f"{cls.__name__}: alias {', '.join(stolen)} collides with another field of that name. "
                "A column name that is also a field name makes writes and hydration ambiguous; "
                "rename the field or choose a different alias."
            )
        seen: dict[str, str] = {}
        for name, column in forward.items():
            if column in seen:
                raise ValueError(
                    f"{cls.__name__}: {seen[column]} and {name} both alias the column {column!r}. "
                    "Each field needs its own column."
                )
            seen[column] = name

    @staticmethod
    def _translate_field(name: str, mapping: Mapping[str, str]) -> str:
        """Map ``name`` through ``mapping``, translating only its first dotted segment.

        A nested path belongs to its root field: if ``password`` is stored as ``password_hash``
        then ``password.inner`` is stored as ``password_hash.inner``. This is the same rule the
        computed-field and atomic-op guards apply to nested paths. An unmapped name passes
        through unchanged, so every call site can translate unconditionally.
        """
        if not mapping or not name:
            return name
        head, separator, rest = name.partition(".")
        mapped = mapping.get(head)
        return name if mapped is None else mapped + separator + rest

    @classmethod
    def get_field_aliases(cls) -> dict[str, str]:
        """Return ``{python_field_name: surrealdb_column}`` for this model's aliased fields.

        ``{}`` on a node when no field declares ``Field(alias=…)``; an edge model always holds
        ``{"in_": "in"}`` (v0.22.0). Returns a copy: the underlying map is cached per class and
        every write path reads it.
        """
        return dict(cls._alias_maps()[0])

    @classmethod
    def to_db_field(cls, name: str) -> str:
        """Translate a Python field name to the SurrealDB column it is stored under."""
        return cls._translate_field(name, cls._alias_maps()[0])

    @classmethod
    def to_py_field(cls, column: str) -> str:
        """Translate a SurrealDB column back to the Python attribute that holds it."""
        return cls._translate_field(column, cls._alias_maps()[1])

    @classmethod
    def _columns_for(cls, data: Mapping[str, Any] | None) -> dict[str, Any]:
        """Re-key a Python-named mapping to the columns it writes to.

        The boundary helper for every wire payload assembled from keyword arguments
        (``merge(**data)``, ``server_values=``). Values are untouched; a model with no aliases
        gets an ordinary copy back.
        """
        if not data:
            return {}
        return {cls.to_db_field(key): value for key, value in data.items()}

    # ==================== Sub-model keys in writes (#218) ====================

    @classmethod
    def _field_named(cls, key: str) -> str | None:
        """The field a keyword write's *key* names, by its Python name or by its column; ``None`` for none."""
        if key in cls.model_fields:
            return key
        name = cls.to_py_field(key)
        return name if name in cls.model_fields else None

    @classmethod
    def _dumped_keyword(cls, key: str, value: Any) -> Any:
        """*value* as ``save()`` writes the field *key* names: its model instances dumped (#218 (c)).

        The model's own serializer dumps an instance holding only that field (built without ``__init__``, so no
        validator or ``model_post_init`` runs), exactly as ``model_dump()`` dumps it in ``save()``: field serializers
        and each sub-model's ``serialize_by_alias`` included. An undeclared key goes through ``__pydantic_extra__``
        under ``extra="allow"``, as ``save()`` writes an extra. The value is taken under the key the dump writes
        (``_sub_keys.dump_key``): the field's column when the model itself has ``serialize_by_alias=True``.

        Raises:
            ValueError: the key is not one ``save()`` writes (undeclared without ``extra="allow"``, or
                ``Field(exclude=True)``), or the serializer fails on an instance holding that field only.
        """
        name = cls._field_named(key)
        target = name if name is not None else key
        extra = cls.model_config.get("extra") == "allow"
        instance = cls.__new__(cls)
        object.__setattr__(instance, "__dict__", {target: value} if name is not None else {})
        object.__setattr__(instance, "__pydantic_extra__", ({} if name is not None else {key: value}) if extra else None)
        object.__setattr__(instance, "__pydantic_fields_set__", {target})
        object.__setattr__(instance, "__pydantic_private__", None)
        try:
            dumped = instance.model_dump(include={target}, warnings=False)
        except Exception as error:
            raise ValueError(
                f"{cls.__name__}.{target} holds a model instance that the model's serializer could not dump on its own; "
                "pass the value as a dict instead."
            ) from error
        if not dumped:  # filtered by ``include``: empty, or the one entry under the key the dump writes
            raise ValueError(
                f"{cls.__name__}: {key!r} holds a model instance but is not a field save() writes "
                "(undeclared, or Field(exclude=True)), so the ORM cannot tell its keys; pass the value as a dict instead."
            )
        return dumped.get(_sub_keys.dump_key(cls, target), next(iter(dumped.values())))

    @classmethod
    def _keyword_parts(cls, data: Mapping[str, Any]) -> list[tuple[str, Any, Any, _sub_keys.Shape]]:
        """``(key, value, what to send, shape)`` for each item of a keyword write's *data* (#218).

        What to send is *value* itself unless it holds a model instance, then :meth:`_dumped_keyword`. The shape is
        that of the field the key names (``_sub_keys.field_shape``): ``None`` for a field whose sub-models are all
        read and written under their names, which keeps v0.22.2's payload.
        """
        parts: list[tuple[str, Any, Any, _sub_keys.Shape]] = []
        for key, value in data.items():
            name = cls._field_named(key)
            sent = cls._dumped_keyword(key, value) if _sub_keys.holds_model(value) else value
            shape = None if name is None else _sub_keys.field_shape(cls, name)
            parts.append((key, value, sent, shape))
        return parts

    @classmethod
    def _assigned_values(cls, data: Mapping[str, Any]) -> dict[str, Any]:
        """Keyword values a ``SET`` assigns whole (``bulk_update()``, ``merge(server_values=…)``), keys as given (#218).

        A model instance is sent as ``save()`` writes it, and every sub-field goes under the key ``save()`` writes it
        under (``_sub_keys.rekeyed``): it replaces the stored object, so no other spelling survives to hide it.
        """
        return {key: _sub_keys.rekeyed(shape, value, sent) for key, value, sent, shape in cls._keyword_parts(data)}

    @classmethod
    def _merge_content(cls, data: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        """The ``MERGE`` content of ``merge(**data)`` and its variables, column-keyed (#218).

        ``(PLAIN_CONTENT, {"data": <payload>})`` unless a sub-model object must go under the spelling the stored
        object uses (``_sub_keys.merged``), then an ``object::from_entries()`` expression reading ``$this``
        (``_sub_keys.content``). A model whose sub-models are all read and written under their names sends v0.22.2's
        payload, the very values given.
        """
        wire: dict[str, Any] = {}
        for key, value, sent, shape in cls._keyword_parts(data):
            column = cls.to_db_field(key)
            wire[column] = _sub_keys.merged(shape, value, sent, (column,))
        if any(isinstance(item, _sub_keys.Entries) for item in wire.values()):
            return _sub_keys.content(wire)
        return PLAIN_CONTENT, {"data": wire}

    @classmethod
    def _py_fields(cls, payload: Mapping[str, Any]) -> list[str]:
        """Name a column-keyed payload's fields the way a signal handler expects them.

        ``update_fields`` reaches user code, which knows the model's Python attributes and not
        the columns behind them — ``if "display" in update_fields`` has to keep working on an
        aliased model, and it is what ``merge()`` has always sent.
        """
        return [cls.to_py_field(key) for key in payload]

    @classmethod
    def get_server_fields(cls) -> frozenset[str]:
        """Return the columns the **server** owns — never volunteered in a write payload.

        The union of two sources, because they are the same thing from the ORM's side:

        - ``model_config = SurrealConfigDict(server_fields=[…])`` — columns a ``DEFINE FIELD …
          DEFAULT``/``VALUE``, an event or a trigger fills in, which the ORM does not define
          itself;
        - this model's computed fields, which are server-owned by construction.

        They differ on one point only, and it is about *explicit* writes rather than payload
        building: naming a computed field in ``merge()``/``bulk_update()`` raises (the server
        would discard it — an invisible no-op), while naming a ``server_fields`` entry is
        allowed, because a caller who spells the column out is deliberately overriding it.

        Raises:
            ValueError: if ``server_fields`` names a field the model does not declare — a typo
                there would otherwise silently protect nothing.
        """
        cached = _SERVER_FIELDS.get(cls)
        if cached is None:
            configured = cls.model_config.get("server_fields") or ()
            if isinstance(configured, str) or not isinstance(configured, Iterable):
                raise TypeError(f"{cls.__name__}: server_fields must be a list of field names, got {configured!r}.")
            names = tuple(configured)
            undeclared = sorted(name for name in names if name not in cls.model_fields)
            if undeclared:
                raise ValueError(
                    f"{cls.__name__}: server_fields names {', '.join(undeclared)}, "
                    f"which {'is' if len(undeclared) == 1 else 'are'} not declared on the model. "
                    "Add the field, or drop the name from server_fields."
                )
            cached = frozenset(names) | frozenset(cls.get_computed_fields())
            _SERVER_FIELDS[cls] = cached
        return cached

    @classmethod
    def get_table_name(cls) -> str:
        """Return the table this model reads and writes — the one name every query path uses.

        ``model_config = SurrealConfigDict(table_name=…)`` when set (v0.22.0); else the class name.
        """
        configured = cls.model_config.get("table_name")
        return configured if isinstance(configured, str) else cls.__name__

    @classmethod
    def get_connection_name(cls) -> str:
        """The connection this model's database calls use right now (v0.29.0) — the full SurrealDB-ORM's method.

        The ``using()`` override when a block is active, else ``model_config = SurrealConfigDict(connection=…)``,
        else ``"default"``. Resolved at every database call (a QuerySet built outside a ``using()`` block and run
        inside it uses the block's connection); a live stream or a change feed resolves it once, when it starts.
        Registration is checked at the first database call, not here.
        """
        active = SurrealDBConnectionManager.get_active_connection_name()
        if active is not None:
            return active
        configured = cls.model_config.get("connection")
        return configured if isinstance(configured, str) else "default"

    @classmethod
    def _connection_manager(cls) -> type[SurrealDBConnectionManager]:
        """The connection class of :meth:`get_connection_name` (v0.29.0): the one way a model reaches its connection.

        :raises ValueError: the connection is not registered — at the model's first database call, never at
            class definition nor in a queryset builder.
        """
        name = cls.get_connection_name()
        try:
            return SurrealDBConnectionManager._manager_for(name)
        except ValueError:
            raise ValueError(
                f"{cls.__name__}: connection {name!r} is not registered. Register it with "
                f"SurrealDBConnectionManager.add_connection({name!r}, …) first."
            ) from None

    @classmethod
    def _endpoint_columns(cls) -> frozenset[str]:
        """Return the columns of this model that hold an edge endpoint (v0.22.0).

        ``in``/``out`` on an edge model, none on a node. The QuerySet hands them to the filter
        builder, which reads a ``"table:id"`` string given for one of them as the record id it
        names (:func:`~surreal_orm_lite.utils.coerce_endpoint`) and refuses text lookups there.
        """
        return frozenset()

    @classmethod
    def _write_protected_fields(cls) -> frozenset[str]:
        """Return the fields of this model no write may change once the record exists (v0.22.0).

        Python names. ``in_``/``out`` on an edge model — SurrealDB ignores a change to an edge's
        endpoints on both lines — none on a node.
        """
        return frozenset()

    @classmethod
    def get_index_primary_key(cls) -> str | None:
        """
        Get the primary key field name for the model.
        """
        if hasattr(cls, "model_config"):  # pragma: no cover
            primary_key = cls.model_config.get("primary_key", None)
            if isinstance(primary_key, str):
                return primary_key

        return None

    def get_id(self) -> None | str | RecordID:
        """
        Get the raw ID of the model instance.

        Returns the value as stored: a native ``RecordID`` for records loaded
        from the database, or the raw value for in-memory instances.
        """
        if hasattr(self, "id"):
            id_value = self.id  # type: ignore[attr-defined]
            return id_value if id_value is not None else None

        if hasattr(self, "model_config"):
            primary_key = self.model_config.get("primary_key", None)
            if isinstance(primary_key, str) and hasattr(self, primary_key):
                primary_key_value = getattr(self, primary_key)
                return primary_key_value if primary_key_value is not None else None

        return None  # pragma: no cover

    def get_raw_id(self) -> str | None:
        """Return the bare identifier portion (without the table prefix)."""
        id_value = self.get_id()
        if id_value is None:
            return None
        if isinstance(id_value, RecordID):
            return str(id_value.id)
        return str(id_value)

    def _record_id(self) -> RecordID | None:
        """Return a ``RecordID`` suitable for passing to SDK 2.0 methods."""
        id_value = self.get_id()
        if id_value is None:
            return None
        if isinstance(id_value, RecordID):
            return id_value
        return RecordID(self.get_table_name(), id_value)

    @classmethod
    def from_db(cls, record: dict | list) -> Self | list[Self]:
        """
        Create an instance from a SurrealDB record.
        """
        if isinstance(record, list):
            return [cls.from_db(rs) for rs in record]  # type: ignore

        return cls(**record)

    @model_validator(mode="before")
    @classmethod
    def set_data(cls, data: Any) -> Any:
        """
        Pre-process data before model validation.
        Extracts the ID from RecordID if present, unless the field accepts RecordID natively.

        A top-level ``timedelta`` field given the SDK's ``Duration`` (what every read returns for a
        SurrealDB ``duration``) gets a ``timedelta``, floored to the microsecond (v0.23.0). The dict is
        copied on that first change, never mutated by it; a value this rule cannot convert (beyond
        ``timedelta.max``, a subclass, any other type) is left as received for Pydantic to judge,
        so the rule itself never raises. A ``timedelta`` below the top level reads the SDK's
        ``Duration`` through :meth:`_read_nested_timedeltas` (#228).
        """
        if isinstance(data, dict) and "id" in data and isinstance(data["id"], RecordID):
            # Only convert to plain string when the id field does not accept RecordID.
            id_field = cls.model_fields.get("id")
            if id_field is not None:
                annotation = id_field.annotation
                args = typing.get_args(annotation)
                field_accepts_record_id = RecordID in (args if args else (annotation,))
            else:
                field_accepts_record_id = False
            if not field_accepts_record_id:
                # Use the RecordID's raw identifier directly. Avoid str(rid).split(":")
                # which yields the SurrealQL-escaped form (e.g. "⟨1⟩") for numeric-looking
                # or special string ids.
                data["id"] = str(data["id"].id)
        kinds = cls._read_kinds()
        if kinds and isinstance(data, dict):
            received = data
            for key, kind in kinds.items():
                if kind != "timedelta" or key not in data:
                    continue
                value = data[key]
                converted = _timedelta_from_sdk(value)
                if converted is not value:
                    if data is received:
                        data = dict(data)
                    data[key] = converted
        return data

    @model_validator(mode="wrap")
    @classmethod
    def _read_nested_timedeltas(cls, data: Any, handler: ModelWrapValidatorHandler[Self]) -> Self:
        """Read the SDK's ``Duration`` in a ``timedelta`` below the top level, as :meth:`set_data` does at the top (#228).

        A sub-model's ``timedelta`` field, ``list[timedelta]``, ``dict[str, timedelta]``,
        ``timedelta | str``…: Pydantic refuses the SDK's ``Duration`` there, which every read
        returns for a SurrealDB ``duration``. When the validation fails on such values, it runs
        once more with each of them converted where Pydantic refused it, floored to the
        microsecond (see ``_validated_with_sdk_timedeltas``), on a copy: the conversion never
        mutates the caller's data. A value the top-level rule would leave alone stays refused, and
        a model without such a value fails as before. A ``wrap`` validator runs outside every
        ``mode="before"`` one, the model's own included, so they run again on the second try, as do
        the hooks inside the model: its sub-models' validators of any mode, ``model_post_init``,
        ``__post_init__``… When the model may run code of the user's on its input
        (:meth:`_runs_input_code`; every hook counts, since a pass-through field such as ``Any``
        hands the input object itself to ``after`` code), the first try validates a deep copy of
        the data and the second starts again from the data as received, so code that changes its
        input in place is applied once to the result. A model whose validation cannot refuse such a
        value (:meth:`_may_refuse_sdk_durations`: no ``timedelta`` but top-level ones ``set_data``
        converts) validates as before #228: ``handler(data)``, nothing checked, copied or retried.
        """
        if not cls._may_refuse_sdk_durations():
            return handler(data)
        return _validated_with_sdk_timedeltas(handler, data, cls._runs_input_code())

    async def refresh(self, tx: Transaction | None = None) -> None:
        """Refresh the model instance from the database.

        When ``tx`` is provided, the read participates in the transaction. This requires an
        ``InteractiveTransaction`` (WebSocket + SurrealDB 3.x); on a ``BufferedTransaction``
        (HTTP or SurrealDB 2.6.x) reads are not supported and this raises ``SurrealDbError``.

        Turns a snapshot (an instance read with ``QuerySet.as_of()``, whose writes are refused) back into
        the current record (v0.26.0). When the record has been deleted since, the existing "no record found"
        ``SurrealDbError`` is raised and the instance stays a snapshot. On a model mixing
        ``AuthenticatedUserMixin``, whose classmethod ``refresh(refresh_token)`` takes this name, call
        ``BaseSurrealModel.refresh(instance)``.

        A ``tx`` of another connection than the model's raises ``SurrealDbError`` before anything (v0.29.0).
        """
        if tx is not None:
            check_transaction(type(self), tx, f"{type(self).__name__}.refresh()")
            if not tx.is_interactive:
                raise SurrealDbError(
                    "refresh() is a read; it requires a WebSocket connection to SurrealDB 3.x "
                    "(native interactive transactions)."
                )
            if not self.get_id():
                raise SurrealDbError("Can't refresh data, not recorded yet.")
            rows = await tx.run_read("SELECT * FROM $rid;", {"rid": self._record_id()})
            record = rows[0] if isinstance(rows, list) and rows else rows
            if not isinstance(record, dict):
                raise SurrealDbError("Can't refresh data, no record found.")
            self._apply_record(record)
            if _snapshot_moment(self) is not None:
                self._surreal_as_of = None
            return
        record_id = self._record_id() if self.get_id() else None
        if record_id is None:
            raise SurrealDbError("Can't refresh data, not recorded yet.")  # pragma: no cover

        client = await type(self)._connection_manager().get_client()
        record = await _client.select(client, record_id)

        if record is None:
            raise SurrealDbError("Can't refresh data, no record found.")  # pragma: no cover

        # SDK 2.0 returns a list even for single record select
        if isinstance(record, list):
            if len(record) == 0:
                raise SurrealDbError("Can't refresh data, no record found.")  # pragma: no cover
            record = record[0]

        # Update current instance with refreshed data (keep native RecordID for id)
        self._apply_record(record)
        if _snapshot_moment(self) is not None:
            self._surreal_as_of = None

    def _write_payload(self, replace: bool = False, keep: Collection[str] = ()) -> dict[str, Any]:
        """Return this instance's data for a write: no ``id``, no client-owned server column.

        Keys come out as **column** names. The re-keying goes through :meth:`_columns_for`
        rather than ``model_dump(by_alias=True)`` on purpose: ``by_alias`` would also honour a
        ``serialization_alias``, which :meth:`_alias_maps` deliberately ignores because it does
        not describe a symmetric column rename. Letting the two disagree would write the row
        under a name that ``filter()``, ``select()`` and ``_apply_record()`` never look for —
        the value would land in the database and become unreachable through the ORM.

        The same holds below the top level (#218): a sub-model's field is written under the key
        ``model_dump()`` writes when a read takes it, which is what v0.22.2 stored, and otherwise
        under the first key a read takes (a ``serialization_alias`` that no validation alias
        names, under ``serialize_by_alias=True``). A sub-model read only through an ``AliasPath``
        of several steps raises ``ValueError``: no key a read takes can hold it. A model whose
        sub-models read and write their fields by name only sends its dump unchanged. A model
        that itself has ``serialize_by_alias=True`` may dump a field under a serialization-only
        key. Resolve sub-models there before mapping top-level keys back to field names.

        What gets excluded depends on what omitting a field *means* in the statement being
        built, which is not the same for a create and a replace:

        - **Computed fields** are excluded always. ``DEFINE FIELD … VALUE`` re-evaluates on
          every write, create and replace alike, so sending one is at best wasted bytes and at
          worst — if the definition has not been applied yet — a ``None`` that nulls the column.
          On SurrealDB 2.x a replace writes them back as their stored value in the statement
          instead (:meth:`_replace_stored_columns`, #267), never the instance's value.
        - **``server_fields``** are excluded from a **create** only. There, omitting the column
          is precisely how the server's ``DEFAULT`` gets to apply. In a **replace**
          (``UPDATE``/``UPSERT … CONTENT``) omission does not mean "server, fill this in": a
          ``DEFAULT`` is a create-time default on both 2.6.x and 3.x, so an omitted optional
          column is *deleted* and an omitted required one is a hard server error. The instance's
          value is therefore kept, which round-trips the server's own value for any record that
          was loaded or saved through the ORM: ``save()`` reads the whole returned row back
          (#261), and a ``datetime`` the instance holds floored to the microsecond keeps the stored
          nanoseconds, within the bounds of :func:`~surreal_orm_lite.utils.replace_content`.

        Args:
            replace: ``True`` for the full-replace paths (``update()``, ``upsert()``), which
                keeps ``server_fields`` in the payload for the reason above.
            keep: ``server_fields`` a caller named explicitly, written on a create after all.
                Only ``*_or_create`` passes it: there the name came from the lookup or from
                ``defaults``, and omitting it would create a row the same lookup cannot find.
                A computed field listed here is still excluded.

        **SDK values at untyped positions are kept** (#222). ``model_dump()`` turns the SDK's
        ``Duration``, ``Range`` and geometries (dataclasses) into dicts of their fields wherever no
        type is declared: an ``Any`` field, ``dict[str, Any]``, ``list[Any]``, an extra. A row loaded
        with such values and written back would store those dicts instead.
        :func:`~surreal_orm_lite._sdk_values.kept` puts each one back, walking the values, never the
        annotations; a model without SDK values gets the dump itself, so its payload is unchanged.
        """
        excluded = {"id", *self.get_computed_fields()}
        if not replace:
            excluded |= self.get_server_fields() - set(keep)
        cls = type(self)
        names: dict[str, str] = {}
        if cls.model_config.get("serialize_by_alias"):
            for name, field in cls.model_fields.items():
                if name in excluded or field.exclude is True:
                    continue
                key = _sub_keys.dump_key(cls, name)
                if key in names:
                    raise ValueError(
                        f"{cls.__name__}: multiple fields share a serialization key {key!r}: "
                        f"{names[key]!r} and {name!r}"
                    )
                names[key] = name
            for key in self.model_extra or {}:
                if key in names and key not in excluded:
                    raise ValueError(
                        f"{cls.__name__}: extra key {key!r} collides with a serialized field; "
                        "migrate the old serialization-only column before writing"
                    )
        payload = _sdk_values.kept(self, self.model_dump(exclude=excluded))
        for name, shape in _sub_keys.shapes_of(type(self)).items():
            key = _sub_keys.dump_key(type(self), name)
            if key in payload:
                payload[key] = _sub_keys.rekeyed(shape, getattr(self, name, None), payload[key], caller=False)
        if cls.model_config.get("serialize_by_alias"):
            # A forced model_dump(by_alias=False) would also change nested models.
            payload = {names.get(key, key): value for key, value in payload.items()}
        return self._columns_for(payload)

    @classmethod
    async def _replace_stored_columns(cls) -> tuple[str, ...]:
        """The columns a full replace (``update()``, ``upsert()``) writes back as their stored value (#267).

        The computed columns, on SurrealDB 2.x only (the line read once per client, ``time_travel.cached_major()``).
        2.x checks a column's ``TYPE`` against the value a replace gives it **before** its ``VALUE`` clause runs: a
        computed column left out of ``CONTENT`` is ``NONE``, which a non-optional ``TYPE`` refuses. Written back as
        ``$this[column]`` (see :func:`~surreal_orm_lite.utils.replace_content`), it passes the check and the ``VALUE``
        clause recomputes it — an expression reading ``$value`` sees the stored value there. From SurrealDB 3 on (the
        embedded engine included) and for a model without computed fields: none, no request, the column left out as
        before. Measured on 2.7.0, 3.3.5 and 4.0.1.
        """
        computed = cls.get_computed_fields()
        if not computed:
            return ()
        client = await cls._connection_manager().get_client()
        if await _time_travel.cached_major(client) >= 3:
            return ()
        return tuple(cls._columns_for(dict.fromkeys(computed)))

    @classmethod
    def _is_write_protected(cls, name: str) -> bool:
        """Whether ``name`` addresses one of :meth:`_write_protected_fields` (v0.22.0).

        ``name`` is a Python field or its column (``in`` as well as ``in_``), possibly a dotted
        path, judged on its first segment: ``out.x`` writes inside ``out``.
        """
        protected = cls._write_protected_fields()
        if not protected:
            return False
        head = name.split(".", 1)[0]
        return head in protected or cls.to_py_field(head) in protected

    @classmethod
    def _reject_endpoint_writes(cls, fields: Iterable[str], context: str) -> None:
        """Raise if ``fields`` names an edge endpoint (``in_``/``in``/``out``) (v0.22.0).

        SurrealDB ignores a change to an existing edge's endpoints on both lines — ``UPDATE …
        MERGE``/``SET``/``PATCH`` write the other fields and silently keep ``in``/``out`` — so such
        a write is an invisible no-op, refused at the call site like a computed-field write. A
        node protects nothing.
        """
        if any(cls._is_write_protected(field) for field in fields):
            raise ValueError(
                f"{context}: `in`/`out` are the endpoints of edge `{cls.__name__}`; SurrealDB ignores a change "
                "to them (both lines), so the ORM refuses it — delete the edge and relate again."
            )

    @classmethod
    def _reject_computed_writes(cls, fields: Iterable[str], context: str) -> None:
        """Raise if ``fields`` names a computed field — or, on an edge model, an endpoint.

        A computed field is set by ``DEFINE FIELD … VALUE``, and the server discards whatever a
        client sends for it — so such a write is an invisible no-op. Raising turns it into an
        error at the call site instead. Update the fields the expression reads.

        An edge's endpoints are the same kind of no-op (v0.22.0, :meth:`_reject_endpoint_writes`),
        checked first. Every write guard routes through here — ``merge()`` and its
        ``server_values=``, ``bulk_update()``, both ``patch()`` entry points
        (:meth:`_reject_computed_patch`) and the atomic helpers (:meth:`_validate_atomic_field`).
        """
        names = list(fields)
        cls._reject_endpoint_writes(names, context)
        computed = cls.get_computed_fields()
        offenders = sorted(field for field in names if field in computed)
        if offenders:
            raise ValueError(
                f"{context}: {', '.join(offenders)} "
                f"{'is a computed field' if len(offenders) == 1 else 'are computed fields'} "
                f"on {cls.__name__}, set server-side by DEFINE FIELD … VALUE and not writable. "
                "Update the fields the expression reads instead."
            )

    @classmethod
    def _reject_undeclared_writes(cls, fields: Iterable[str]) -> None:
        """Raise if ``fields`` (Python names) names a field the model does not declare.

        A model that opts into extra fields (``model_config = ConfigDict(extra="allow")``) keeps
        them. Shared by ``*_or_create`` and the typed ``relate()``: a caller who mistypes a
        field name wants to hear about it rather than lose the value.
        """
        if cls.model_config.get("extra") == "allow":
            return
        undeclared = sorted(field for field in fields if field not in cls.model_fields)
        if undeclared:
            raise SurrealDbError(
                f"{cls.__name__} does not declare {', '.join(undeclared)}; "
                "remove the key, add the field to the model, or set "
                'model_config = ConfigDict(extra="allow") to store undeclared fields.'
            )

    @classmethod
    def _validate_atomic_field(cls, field: str) -> str:
        """Validate an atomic-op target and return the **column** it addresses.

        Dotted paths are legal here (``validate_field_name`` allows them for nested fields),
        so the guard compares the **first** segment: a computed field is server-owned in full,
        making ``tag_count.items`` no more writable than ``tag_count`` — the same rule the
        patch guard applies to ``/tag_count/0``.

        The translated name is returned rather than merely validated because the caller
        interpolates it straight into a ``SET`` clause (v0.18.0). Handing back the Python name
        would compile ``amount = array::append(amount, …)`` for a field stored as ``amt``,
        which SurrealDB happily honours — by creating a second, phantom column and leaving the
        real one untouched.
        """
        validate_field_name(field, "atomic field")
        cls._reject_computed_writes([field.split(".", 1)[0]], "atomic operation")
        return cls.to_db_field(field)

    @classmethod
    def _reject_computed_patch(cls, operations: list[dict[str, Any]], context: str) -> None:
        """Raise if a JSON Patch document writes a computed field or an edge endpoint.

        ``patch()`` is a write like any other, so it gets the same guard as ``merge()`` —
        without it, ``{"op": "replace", "path": "/full_name", …}`` would be accepted here and
        silently dropped by the server, which is the exact invisible no-op this guard exists to
        prevent.

        Only the **top-level** pointer segment is checked: a computed field is server-owned in
        full, so writing ``/full_name/0`` is no more legal than writing ``/full_name``. Both
        ``path`` and — for ``move``, which removes its source — ``from`` count as writes;
        ``copy`` only reads its ``from``.

        The empty pointer ``""`` is RFC 6901's **whole document**, so it writes every field at
        once and cannot be judged on its segment. It is judged on the keys of its ``value``
        instead — replacing the document with an object that omits the computed fields is a
        legitimate write, naming one is not.

        On an edge model the same rules refuse ``/in`` (or ``/in_``) and ``/out``, a pointer below
        them and a whole-document value naming them (v0.22.0); a ``remove`` of the whole document
        removes them too, so it is refused.

        Call **after** :func:`validate_patch_operations`, which guarantees the shape relied on
        here.
        """
        targets: list[str] = []
        for op in operations:
            pointers = [op["path"]]
            if op.get("op") == "move":
                pointers.append(op["from"])
            for pointer in pointers:
                if pointer == "":
                    value = op.get("value")
                    # No inspectable value (e.g. ``remove`` on the whole document) — treat it
                    # as touching everything the server owns, and an edge's endpoints.
                    if isinstance(value, dict):
                        targets.extend(cls._pointer_segment_field(str(key)) for key in value)
                    else:
                        targets.extend(cls.get_computed_fields())
                        targets.extend(cls._write_protected_fields())
                    continue
                targets.append(cls._pointer_segment_field(cls._pointer_head(pointer)))
        cls._reject_computed_writes(targets, context)

    @staticmethod
    def _pointer_head(pointer: str) -> str:
        """Return a JSON Pointer's first reference token, RFC 6901 escapes decoded."""
        segment = pointer.split("/")[1] if "/" in pointer else ""
        return segment.replace("~1", "/").replace("~0", "~")

    @classmethod
    def _pointer_segment_field(cls, segment: str) -> str:
        """Name the Python field a pointer's top-level segment addresses, in either vocabulary.

        ``patch()`` accepts ``/display`` and ``/display_name`` alike, so the guard has to fold
        both onto the field name ``_reject_computed_writes`` compares against. The alias map is
        a bijection (see :meth:`_reject_ambiguous_aliases`), so no segment can mean two fields.
        The maps are used directly rather than through ``to_db_field`` because a reference
        token is a literal key: a ``.`` in it is not a nested path.
        """
        forward, reverse = cls._alias_maps()
        column = forward.get(segment, segment)
        return reverse.get(column, column)

    @classmethod
    def _pointer_to_column(cls, pointer: str) -> str:
        """Rewrite a JSON Pointer's top-level segment to the column it addresses."""
        if not pointer:
            return pointer
        _, separator, rest = pointer[1:].partition("/")
        head = cls._pointer_head(pointer)
        column = cls._alias_maps()[0].get(head, head).replace("~", "~0").replace("/", "~1")
        return f"/{column}{separator}{rest}"

    @classmethod
    def _columns_for_patch(cls, operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return a copy of a JSON Patch document whose pointers address columns (v0.18.0).

        A pointer is written against the model like every other argument, so ``/display``
        has to reach the server as ``/display_name`` — sent verbatim, SurrealDB creates a
        phantom ``display`` column, leaves the real one alone, and the row it returns never
        maps back onto the attribute. A pointer already naming the column passes through
        unchanged, so callers who wrote ``/display_name`` keep working.

        ``path`` and ``from`` are rewritten; a whole-document operation (``path == ""``) has
        its object ``value`` re-keyed instead. The caller's list and dicts are not mutated.
        """
        rewritten: list[dict[str, Any]] = []
        for op in operations:
            copy = dict(op)
            copy["path"] = cls._pointer_to_column(op["path"])
            if "from" in op:
                copy["from"] = cls._pointer_to_column(op["from"])
            if op["path"] == "" and isinstance(op.get("value"), dict):
                copy["value"] = cls._columns_for(op["value"])
            rewritten.append(copy)
        return rewritten

    async def _do_save(self, tx: Transaction | None = None, keep: Collection[str] = ()) -> tuple[Self, bool]:
        """Internal save logic. Returns (self, created).

        When ``tx`` is provided the CREATE statement is buffered (deferred to commit)
        and the in-memory instance is returned as-is. Buffered creates require an
        explicit record id, which is bound (``$rid``), never written into the statement,
        so every id shape works: a compound id such as ``pair:[User:alice, User:bob]``
        included. ``keep`` is forwarded to :meth:`_write_payload`.

        The row the server returns is applied to the instance (:meth:`_apply_record`), with an
        explicit id as without one, directly as in an interactive transaction (#261): the
        instance then holds what the record holds, ``DEFAULT``-filled sub-fields, values the
        server coerced and the types a read gives included. An explicit id is kept as given
        (a ``str`` stays a ``str``); an auto id is the server's ``RecordID``. A buffered
        transaction returns no row before commit: the instance keeps its values there.
        """
        record_id = self._record_id()
        data = self._write_payload(keep=keep)
        table = self.get_table_name()

        if tx is not None:
            if record_id is not None:
                rows = await tx.add("CREATE $rid CONTENT $data;", {"rid": record_id, "data": data})
                # An interactive transaction (3.x/WebSocket) answers with the created row, applied
                # exactly as the non-tx path does. A buffered transaction defers the statement and
                # has nothing to return yet: the instance keeps its values (server-owned fields stay
                # None) until it is refreshed after commit.
                self._apply_record(rows, exclude=("id",))
                return self, True
            if not tx.is_interactive:
                raise SurrealDbError(
                    "save(tx=...) requires an explicit id on a buffered transaction "
                    "(auto-id requires a WebSocket connection to SurrealDB 3.x)."
                )
            rows = await tx.add(f"CREATE {table} CONTENT $data;", {"data": data})
            self._apply_record(rows)
            return self, True

        payload = _encoding.encode(data)  # issue #325: refused before any client is asked for
        client = await type(self)._connection_manager().get_client()

        if record_id is not None:
            # SDK 2.0 raises a structured exception instead of returning a string.
            # The "already exists" error maps to AlreadyExistsError on SurrealDB 3.x
            # but to InternalError on 2.x (no structured kind) — both subclass
            # ServerError, so catch the base and match on the message to stay
            # faithful to the original "already exists" contract across versions.
            try:
                record = await _client.create(client, record_id, payload)
            except ServerError as e:
                if "already exists" in str(e).lower():
                    raise SurrealDbError(f"There was a problem with the database: {e}") from e
                raise
            # Apply the whole row (#261): the fields the SERVER owns (computed fields, `server_fields`),
            # the sub-fields a DEFAULT filled and the values it coerced are readable straight after
            # save(), and a following update() writes them back unchanged. _apply_record gives each
            # field the type a read gives. The id stays the one the caller gave.
            self._apply_record(record, exclude=("id",))
            return self, True

        # Auto-generate the ID
        record = await _client.create(client, table, payload)  # pragma: no cover

        if isinstance(record, list):
            raise SurrealDbError("Can't save data, multiple records returned.")  # pragma: no cover

        if record is None:
            raise SurrealDbError("Can't save data, no record returned.")  # pragma: no cover

        # Update current instance with the auto-generated ID (kept as native RecordID)
        if isinstance(record, dict):
            self._apply_record(record)
            return self, True

        raise SurrealDbError("Can't save data, no record returned.")  # pragma: no cover

    @staticmethod
    def _validate_server_values(
        server_values: Mapping[str, Any] | None,
        extra_vars: Mapping[str, Any] | None,
    ) -> None:
        """Validate the ``server_values`` / ``extra_vars`` pair before compiling a statement.

        Key syntax is checked later by :func:`build_set_clause`; what must be caught here
        is (a) a non-``SurrealFunc`` server value — once merged with the field data the
        two are indistinguishable, so it would silently be bound as a literal string
        instead of evaluated — and (b) ``extra_vars`` with nothing to reference them.
        """
        if extra_vars and not server_values:
            raise ValueError("extra_vars requires server_values: no SurrealFunc expression could reference them.")
        for key, value in (server_values or {}).items():
            if not isinstance(value, SurrealFunc):
                raise TypeError(
                    f"server_values[{key!r}] must be a SurrealFunc, got {type(value).__name__!r}. "
                    "Wrap the expression: SurrealFunc('time::now()')."
                )

    async def _do_save_server(
        self,
        tx: Transaction | None = None,
        server_values: Mapping[str, SurrealFunc] | None = None,
        extra_vars: Mapping[str, Any] | None = None,
    ) -> tuple[Self, bool]:
        """Internal save routed through ``CREATE … SET`` so server functions are evaluated.

        The native SDK ``create()`` sends data as values, so a ``SurrealFunc`` would be
        stored as its literal text. This path compiles one ``SET`` clause instead —
        functions inlined, every other value bound — which SurrealDB evaluates
        server-side. ``CONTENT $data SET …`` is not valid SurrealQL (verified on 2.6.5
        and 3.1.3), hence the full clause rather than a hybrid.
        """
        record_id = self._record_id()
        # _write_payload() is already column-keyed; server_values arrive under Python names, so
        # they are translated here — otherwise an aliased field would compile a SET against a
        # column that does not exist.
        merged: dict[str, Any] = {**self._write_payload(), **self._columns_for(server_values)}
        clause, variables = build_set_clause(merged)

        if record_id is not None:
            variables["rid"] = record_id
            statement = f"CREATE $rid SET {clause};"
        else:
            if tx is not None and not tx.is_interactive:
                raise SurrealDbError(
                    "save(tx=...) requires an explicit id on a buffered transaction "
                    "(auto-id requires a WebSocket connection to SurrealDB 3.x)."
                )
            table = self.get_table_name()
            validate_alias_name(table)
            statement = f"CREATE {table} SET {clause};"

        # `rid` is reserved on both branches (it is only *bound* on the explicit-id one), so
        # extra_vars validation behaves identically either way.
        variables = merge_extra_vars(variables, extra_vars, reserved=("rid",))

        if tx is not None:
            rows = await tx.add(statement, variables)
            self._apply_record(rows)  # interactive: applies; buffered: None → stale until commit
            return self, True

        encoded = _encoding.encode(variables)  # issue #325: refused before any client is asked for
        client = await type(self)._connection_manager().get_client()
        try:
            rows = await _client.query(client, statement, encoded)
        except ServerError as e:
            # Same normalisation as the native path: "already exists" is an ORM error.
            if "already exists" in str(e).lower():
                raise SurrealDbError(f"There was a problem with the database: {e}") from e
            raise
        if not rows:
            raise SurrealDbError("Can't save data, no record returned.")
        self._apply_record(rows)
        return self, True

    @_cache.invalidates("self", refuse=_write_refusals("save()"))
    async def _save_naming(self, fields: Iterable[str], tx: Transaction | None = None) -> Self:
        """``save()`` that also writes the ``server_fields`` among ``fields``.

        Backs the create branch of ``get_or_create``/``update_or_create``, where a server field
        can legitimately be named — as a lookup criterion or in ``defaults`` — and must then be
        stored, or the next identical lookup would miss the row and create another one. It refuses a
        materialized view and a snapshot as ``save()`` does, naming ``save()``, before its table is noted
        on the transaction (#315) — also when it writes a server field, which does not go through ``save()``.
        """
        keep = frozenset(fields) & self.get_server_fields()
        if not keep:
            return await self.save(tx=tx)
        return await self._save_with_signals(functools.partial(self._do_save, keep=keep), tx)

    @_cache.invalidates("self", refuse=_write_refusals("save()"), refuse_args=_save_arguments)
    async def save(
        self,
        tx: Transaction | None = None,
        server_values: Mapping[str, SurrealFunc] | None = None,
        extra_vars: Mapping[str, Any] | None = None,
    ) -> Self:
        """
        Save the model instance to the database.

        When ``tx`` is provided, the CREATE statement is buffered onto the
        transaction instead of being executed immediately.

        Emits pre_save and post_save signals. ``around_save`` wraps the actual write,
        so in a transaction (``tx`` provided) it is NOT emitted — the write happens at
        commit, not here — consistent with update/merge/delete in tx mode. ``post_save``
        is deferred until the transaction commits successfully; if the tx rolls back,
        ``post_save`` is NOT emitted (the write never happened).

        Args:
            tx: Optional transaction the CREATE is buffered onto.
            server_values: Field name → :class:`~surreal_orm_lite.functions.SurrealFunc`,
                evaluated **by the server** (``time::now()``, ``rand::uuid::v7()``, …)
                rather than in Python. A server value overrides a model field of the same
                name. Providing it routes the write through ``CREATE … SET``.
            extra_vars: Extra query variables the expressions reference, bound (never
                interpolated) — this is how user input reaches a function safely. Requires
                ``server_values``; a key colliding with an internal binding raises.

        Example:
            >>> await player.save(server_values={"joined_at": SurrealFunc("time::now()")})
            >>> await user.save(
            ...     server_values={"pwd": SurrealFunc("crypto::argon2::generate($password)")},
            ...     extra_vars={"password": raw_password},
            ... )

        The row the server returns is applied to the instance (#261), with an explicit id as
        without one: right after ``save()`` it holds what the record holds — ``server_fields``,
        computed fields, the sub-fields a ``DEFAULT`` filled, the values the server coerced —
        each field with the value a read gives, the model's validators included (an enum, a
        ``tuple``, a set, a ``date``, a ``float`` stored as ``decimal``…). An explicit id stays as
        given; an auto id becomes the server's ``RecordID``.

        Note:
            In a **buffered** transaction (HTTP or SurrealDB 2.6.x) the server-computed
            values are unknown until commit, so the instance keeps its pre-save values for
            those fields — ``refresh()`` after commit if you need them.

        An invalid ``server_values``/``extra_vars`` pair, or a computed field or an edge endpoint in
        ``server_values``, is refused before any signal or request and before the model's table is
        noted on ``tx``, which a refused call leaves as it was (#320).
        """
        if server_values:
            do_op = functools.partial(self._do_save_server, server_values=server_values, extra_vars=extra_vars)
            return await self._save_with_signals(do_op, tx)
        return await self._save_with_signals(self._do_save, tx)

    def _apply_record(self, record: Any, only: Iterable[str] | None = None, exclude: Collection[str] = ()) -> None:
        """Copy a returned DB row's fields onto this instance (id kept as native ``RecordID``).

        Accepts the raw SDK result (a row dict, a single-element list, or ``None``) and applies
        only the fields the model declares, and its extras (:meth:`_set_synced`). Shared by every
        write path that gets a row back (``_do_save``, ``_do_upsert``, ``patch``, the atomic
        helpers, the ``server_values`` paths) so the "apply the row the server gave back" step
        lives in one place. A ``None``/empty result is a no-op — callers that must distinguish
        "no row" from "nothing to apply" check first.

        Values are written without validating the instance itself (:meth:`_set_synced`): a
        frozen field is still updated. ``only`` restricts the copy to a few known fields.

        A row arrives keyed by **column**, so each key is translated back to its Python field
        name first (v0.18.0). ``only`` and ``exclude`` are therefore matched on Python names —
        the same vocabulary the callers use, since they pass things like ``get_server_fields()``.

        Each field takes the value a read gives (#228; every field since #261, see
        :meth:`_sync_fields`). The ``id`` keeps the native ``RecordID``. Top-level ``timedelta``
        and ``Duration`` fields get the SDK's ``Duration`` converted (v0.23.0), and top-level
        geometry fields the SDK's geometries, as the ORM's geometry classes (v0.24.0). Every
        other declared field (a geometry field holding anything but an SDK geometry, a stored
        GeoJSON object…, included) takes its value from the whole row validated as
        :meth:`from_db` validates it, the model's own validators included
        (:meth:`_validated_row`): a sub-model field holds its declared instance, with the ORM's
        durations, ``timedelta``s, ranges and geometries (:meth:`_read_nested_timedeltas`); an
        enum field the enum, not the SDK's ``str`` or ``int``; a ``tuple``, set, ``date`` or
        ``Range`` field its declared type, not the SDK's ``list``, midnight ``datetime`` or
        ``Range``; a ``float`` field stored as ``decimal`` a ``float``, not a ``Decimal``. When
        the row does not validate, each field is validated alone (:meth:`_validated_on_sync`),
        unless the model's own validators may reshape it, and a value that still does not
        validate is applied as received, so this never raises. A column the model does not
        declare goes, as received, where a read puts it (:meth:`_set_synced`): to the extras under
        ``extra="allow"``, nowhere otherwise. Since the row holds what ``model_dump()`` wrote, that
        includes a Pydantic ``@computed_field``'s column, which never reaches the property (#261
        review).

        Args:
            only: restrict the copy to these field names. ``None`` (default) applies every field
                in the row.
            exclude: field names never copied (#261: ``save()`` with an explicit id keeps the id it
                was given).
        """
        if isinstance(record, list):
            record = record[0] if record else None
        if not isinstance(record, dict):
            return
        allowed = None if only is None else set(only)
        kinds = self._read_kinds()
        validated = self._sync_fields()
        values: dict[str, Any] = {}
        pending: list[str] = []
        for column, value in record.items():
            key = self.to_py_field(column)
            if (allowed is not None and key not in allowed) or key in exclude:
                continue
            kind = kinds.get(key)
            if kind == "timedelta":
                value = _timedelta_from_sdk(value)
            elif kind == "duration":
                value = _duration_from_sdk(value)
            elif kind == "geometry":
                value = _geo._geometry_from_sdk(value)
            if key in validated and not (kind == "geometry" and (value is None or isinstance(value, _geo.Geometry))):
                pending.append(key)
            values[key] = value
        if pending:
            row = self._validated_row(record)
            for key in pending:
                values[key] = getattr(row, key) if row is not None else self._validated_on_sync(key, values[key])
        self._set_synced(values)

    def _set_synced(self, values: Mapping[str, Any]) -> None:
        """Write ``values``, keyed by Python name, where a read holds them, without validating the instance (#261 review).

        A field the model declares is set with ``object.__setattr__``, so a frozen field is still updated. Any other
        key but ``id`` goes to ``__pydantic_extra__`` under ``extra="allow"``, where :meth:`from_db` puts the columns
        the model does not declare, and is dropped otherwise. So a key naming a property (a Pydantic
        ``@computed_field``, whose value ``model_dump()`` writes to the record), a method (``json``) or any other
        class attribute never becomes an attribute of the instance: it neither raises nor hides that attribute.
        """
        fields = type(self).model_fields
        extra = self.__pydantic_extra__
        for key, value in values.items():
            if key in fields:
                object.__setattr__(self, key, value)
            elif extra is not None and key != "id":
                extra[key] = value

    def _sync_after_merge(
        self,
        rows: Any,
        refresh: bool,
        data: Mapping[str, Any],
        server_values: Mapping[str, Any],
    ) -> None:
        """Bring this instance in step after a merge, from the row the server sent back.

        ``refresh=True`` applies that row and treats its absence as "no record found" — an
        ``UPDATE`` matching nothing is not a server error, it just returns nothing. Under
        ``refresh=False`` the statement asked for no row (or, in a buffered transaction, has not
        run yet), so emptiness carries no information and only the literal ``data`` can be
        applied: see :meth:`_apply_merge_data_locally`.
        """
        if not refresh:
            self._apply_merge_data_locally(data, server_values)
            return
        if not rows:
            raise SurrealDbError("Can't merge data, no record found.")
        self._apply_record(rows)

    def _apply_merge_data_locally(self, data: Mapping[str, Any], server_values: Mapping[str, Any]) -> None:
        """Apply a merge's literal kwargs to this instance without consulting the server.

        The fallback whenever no row comes back: a buffered transaction (nothing has run yet)
        or ``refresh=False`` (the row was deliberately not requested). A kwarg that
        ``server_values`` overrode is skipped — writing it would leave the instance holding a
        value that never reached the database. Keys here are Python field names, written as
        :meth:`_set_synced` writes them.
        """
        self._set_synced({key: value for key, value in data.items() if key not in server_values})

    async def _run_update(
        self,
        statement: str,
        variables: dict[str, Any],
        refresh: bool,
        data: Mapping[str, Any],
        server_values: Mapping[str, Any],
    ) -> None:
        """Run a compiled merge ``UPDATE`` outside a transaction and sync this instance.

        A missing **table** returns no rows on 2.6.x but raises ``NotFoundError`` on 3.x (the
        divergence the read paths normalise since v0.7.0); both become the same
        ``SurrealDbError`` as a missing record, so every merge path fails identically on both
        DB lines. That holds under ``refresh=False`` too: the server raises for a missing table
        whatever the statement asks back.
        """
        encoded = _encoding.encode(variables)  # issue #325: refused before any client is asked for
        client = await type(self)._connection_manager().get_client()
        try:
            rows = await _client.query(client, statement, encoded)
        except NotFoundError as e:
            raise SurrealDbError("Can't merge data, no record found.") from e
        self._sync_after_merge(rows, refresh, data, server_values)

    async def _merge_native(
        self, record_id: Any, merge_content: str, bound: dict[str, Any], data: Mapping[str, Any], refresh: bool
    ) -> None:
        """Run a non-transactional ``merge()`` without ``server_values``.

        The SDK's ``merge()`` already answers with the merged row, which is everything a
        re-read would return — so the instance is synced from it in one round-trip, and its
        emptiness still reports a record that does not exist. ``refresh=False`` needs
        ``RETURN NONE``, which the SDK method cannot express, so that case is compiled, and so is
        a content that picks the stored spelling of a sub-model (#218, :meth:`_merge_content`):
        the ``UPDATE`` returns the merged row too.
        """
        if not refresh or merge_content != PLAIN_CONTENT:
            statement = f"UPDATE $rid MERGE {merge_content}{'' if refresh else ' RETURN NONE'};"
            await self._run_update(statement, {"rid": record_id, **bound}, refresh, data, {})
            return
        wire_data = bound["data"]
        encoded = _encoding.encode(wire_data)  # issue #325: refused before any client is asked for
        client = await type(self)._connection_manager().get_client()
        try:
            row = await _client.merge(client, record_id, encoded)
        except NotFoundError as e:
            raise SurrealDbError("Can't merge data, no record found.") from e
        self._sync_after_merge(row, True, data, {})

    async def _save_with_signals(
        self,
        do_op: Callable[..., Awaitable[tuple[Self, bool]]],
        tx: Transaction | None,
    ) -> Self:
        """Shared ``save``/``upsert`` signal envelope around the concrete write ``do_op``.

        Emits ``pre_save`` → (``around_save`` wrap) → ``post_save``. In a transaction the write
        is buffered, so ``around_save`` is skipped and ``post_save`` is deferred to a
        successful commit — identical for both ``save()`` (``do_op=_do_save``) and ``upsert()``
        (``do_op=_do_upsert``), so the contract can't drift between them.
        """
        sender = self.__class__
        has_signals = pre_save.has_handlers(sender) or post_save.has_handlers(sender) or around_save.has_handlers(sender)

        if not has_signals:
            result, _created = await do_op(tx=tx)
            return result

        await pre_save.send(sender, instance=self)

        if tx is not None:
            result, created = await do_op(tx=tx)
            tx.enqueue_post_commit(lambda: post_save.send(sender, instance=self, created=created))
            return result

        async with around_save.wrap(sender, instance=self):
            result, created = await do_op(tx=tx)

        await post_save.send(sender, instance=self, created=created)
        return result

    async def _do_upsert(self, tx: Transaction | None = None) -> tuple[Self, bool]:
        """Internal upsert logic. Returns (self, created).

        Runs ``UPSERT $rid CONTENT $data`` through ``client.query()`` (or the transaction) —
        a full REPLACE: the record is created if absent, or entirely replaced if present
        (fields omitted from the model are dropped). An explicit id is required (there is
        nothing to match without one); it is bound (``$rid``), never written into the
        statement, so every id shape works: a compound id such as
        ``pair:[User:alice, User:bob]`` included. ``created`` is read from the statement's
        ``$before`` (``None`` → the row did not exist), so the ``post_save`` signal reports it
        truthfully — at no extra round-trip. A payload holding a ``datetime`` keeps the stored
        datetimes it did not change, as :meth:`update` does (#261, :func:`replace_content`).

        When ``tx`` is provided the ``UPSERT`` statement is buffered (deferred to commit);
        on an interactive transaction the returned row is applied to ``self``.
        """
        record_id = self._record_id()
        if record_id is None:
            raise SurrealDbError(
                "upsert() requires an explicit id (there is nothing to match without one); "
                "use save() to create a record with an auto-generated id."
            )
        data = self._write_payload(replace=True)

        # RETURN $before, $after reports both states of the row in a single statement, so
        # `created` is the truth rather than an assumption (issue #156). Verified on
        # SurrealDB 2.6.x and 3.x alike.
        content, bound = replace_content(data, stored=await self._replace_stored_columns())
        statement = f"UPSERT $rid CONTENT {content} RETURN $before AS before, $after AS after;"
        variables = {"rid": record_id, **bound}

        if tx is not None:
            rows = await tx.add(statement, variables)
            before, after = self._split_upsert_result(rows)
            self._apply_record(after if after is not None else rows)
            return self, before is None

        encoded = _encoding.encode(variables)  # issue #325: refused before any client is asked for
        client = await type(self)._connection_manager().get_client()
        rows = await _client.query(client, statement, encoded)
        before, after = self._split_upsert_result(rows)
        self._apply_record(after if after is not None else rows)
        return self, before is None

    @staticmethod
    def _split_upsert_result(rows: Any) -> tuple[Any, Any]:
        """Unwrap ``[{"before": …, "after": …}]`` into ``(before, after)``.

        A buffered transaction returns nothing at ``add()`` time, and a server that answers
        in an unexpected shape must not crash the write, so anything unrecognised degrades
        to ``(None, None)`` — the caller then reports ``created=True``, the pre-0.14.3
        behaviour.
        """
        if isinstance(rows, list) and rows and isinstance(rows[0], dict) and "after" in rows[0]:
            return rows[0].get("before"), rows[0].get("after")
        return None, None

    @_cache.invalidates("self", refuse=_write_refusals("upsert()", signup=True))
    async def upsert(self, tx: Transaction | None = None) -> Self:
        """
        Insert the model instance, or fully replace it if a record with the same id exists.

        Runs ``UPSERT $rid CONTENT $data``, the record id bound as a query parameter: this is
        REPLACE semantics, so any field omitted from the model is removed from the stored
        record. For a partial update use ``merge()`` instead. An explicit id is required.
        A ``datetime`` written back unchanged keeps the stored nanoseconds, and on SurrealDB 2.x a
        ``Computed`` column is written back as its stored value, as in :meth:`update` (#267).

        When ``tx`` is provided, the ``UPSERT`` is buffered onto the transaction.

        Emits the same signals as ``save()`` (``pre_save``/``around_save``/``post_save``);
        in a transaction ``around_save`` is skipped and ``post_save`` is deferred to a
        successful commit (consistent with ``save(tx=)``).

        The view, snapshot and SG1 refusals below come before the model's table is noted on
        ``tx``: a call they refuse leaves nothing on the transaction — no statement, and no table
        noted as written, so a later ``define_indexes(tx=…)`` of the model is not refused for it
        and the commit drops no cached read for it (#315).

        Raises:
            TypeError: the model is a materialized view (W1); or an auth model
                (``AuthenticatedUserMixin``) with a field SIGNUP writes that ``Field(exclude=True)``
                keeps out of ``model_dump()`` (SG1, #310): the replace would drop its stored value
                (a password hash) — before any signal, transaction use or request, with or
                without ``tx``.
            SurrealDbError: the instance is a snapshot read with ``as_of()``.
        """
        return await self._save_with_signals(self._do_upsert, tx)

    @_cache.invalidates("self", refuse=_write_refusals("update()", signup=True), refuse_args=_update_arguments)
    async def update(self, tx: Transaction | None = None) -> Any:
        """
        Update the model instance to the database.

        A full replace (``UPDATE $rid CONTENT …``): every field the instance holds is written, and a
        field it does not hold is removed from the record. After a call that applied the returned
        row (``save()``, ``refresh()``, ``merge()``…), the instance holds the values a read gives
        (#261), and those are written: a ``float`` field stored in a ``decimal`` column writes the
        float's rounding (declare ``Decimal`` to keep every digit), and under ``extra="allow"`` the
        columns in ``model_extra`` are written back, not removed. When ``tx`` is provided, the UPDATE
        statement is buffered onto the transaction instead of being executed immediately. The
        record id is bound (``$rid``), never written into the statement, so every id shape works —
        an array id such as ``follows:[User:alice, User:bob]`` included.

        A ``datetime`` keeps the stored value when that value floors to it at the microsecond
        (#261): SurrealDB stores nanoseconds, which Python and the SDK read floored to the
        microsecond, so writing a datetime back unchanged would change the stored one and a
        ``READONLY`` field would refuse it. An instance loaded with ``get()`` or written with
        ``save()`` therefore updates a record whose ``READONLY`` datetimes are top-level fields, on
        SurrealDB 2.x, 3.x and the embedded engine, and the stored datetimes keep their
        nanoseconds; a datetime you changed is written as you set it (and still refused by a
        ``READONLY`` field). So that the statement stays bounded, only the top-level datetimes are
        sure to be kept, up to 32. Below the top level (in a sub-model, a ``list`` or a ``tuple``,
        down to three levels) a datetime is kept only while the values rebuilt to reach it fit in
        what the fields before it left of those 32, which depends on the data: a list of
        timestamped items before a sub-model is enough to use it up. A datetime not kept, and one in
        a set, is written as sent, so a ``READONLY`` field holding one may refuse ``update()``:
        change such a record with :meth:`merge`. See
        :func:`~surreal_orm_lite.utils.replace_content`. Without a datetime to keep, the statement
        is the SDK's ``update()``, as before.

        A ``Computed`` field is not written from the instance. SurrealDB 2.x checks a column's
        ``TYPE`` before its ``VALUE`` clause runs, so a computed column with a non-optional ``TYPE``
        (a generated ``updated: Computed[datetime]``) left out refused the replace: on 2.x it is
        written back as its stored value (``$this``) and the ``VALUE`` clause recomputes it (#267,
        the server line read once per client). From SurrealDB 3 on it is left out and recomputed.
        An expression reading ``$value`` therefore sees the stored value on 2.x, ``NONE`` on 3.x.

        Emits pre_update, post_update, and around_update signals. In tx mode,
        ``around_update`` is skipped (the write is deferred to commit) and
        ``post_update`` only fires after a successful commit.

        Returns:
            The updated row as the SDK reads it (``[]`` for a record that does not exist), or
            ``None`` in a transaction.

        The view, snapshot and SG1 refusals below, then the missing id, come before the model's
        table is noted on ``tx``: a call they refuse leaves nothing on the transaction — no
        statement, and no table noted as written, so a later ``define_indexes(tx=…)`` of the model
        is not refused for it and the commit drops no cached read for it (#315, #320). Outside a
        transaction, it drops no cached read either.

        Raises:
            TypeError: the model is a materialized view (W1); or an auth model
                (``AuthenticatedUserMixin``) with a field SIGNUP writes that ``Field(exclude=True)``
                keeps out of ``model_dump()`` (SG1, #310): the replace would drop its stored value
                (a password hash) — before any signal, transaction use or request, with or
                without ``tx``.
            SurrealDbError: the instance is a snapshot read with ``as_of()``, or it has no id.
        """
        sender = self.__class__
        data = self._write_payload(replace=True)
        record_id = self._record_id()
        assert record_id is not None  # refused by _update_arguments() (#320)
        content, bound = replace_content(data, stored=await self._replace_stored_columns())

        has_signals = pre_update.has_handlers(sender) or post_update.has_handlers(sender) or around_update.has_handlers(sender)

        if tx is not None:
            statement = f"UPDATE $rid CONTENT {content};"
            variables = {"rid": record_id, **bound}
            if not has_signals:
                await tx.add(statement, variables)
                return None
            update_fields = self._py_fields(data)
            await pre_update.send(sender, instance=self, update_fields=update_fields)
            await tx.add(statement, variables)
            tx.enqueue_post_commit(lambda: post_update.send(sender, instance=self, update_fields=update_fields))
            return None

        if not has_signals:
            return await self._replace_direct(record_id, data, content, bound)

        update_fields = self._py_fields(data)
        await pre_update.send(sender, instance=self, update_fields=update_fields)

        async with around_update.wrap(sender, instance=self, update_fields=update_fields):
            result = await self._replace_direct(record_id, data, content, bound)

        await post_update.send(sender, instance=self, update_fields=update_fields)

        return result

    async def _replace_direct(self, record_id: RecordID, data: dict[str, Any], content: str, bound: dict[str, Any]) -> Any:
        """Run ``update()`` outside a transaction, ``content`` and ``bound`` being :func:`replace_content` of ``data``.

        A payload without a ``datetime`` to keep goes through the SDK's ``update()``, as before #261. Otherwise the compiled
        ``UPDATE $rid CONTENT …`` goes through ``client.query()``, and its single row is unwrapped as the SDK's
        ``update()`` unwraps it, so ``update()`` returns the same thing either way. The values are encoded before the
        client is asked for (issue #325): a value the ORM cannot send is refused before the write reaches the database.
        """
        if content == PLAIN_CONTENT:
            encoded = _encoding.encode(data)
            client = await type(self)._connection_manager().get_client()
            return await _client.update(client, record_id, encoded)
        encoded = _encoding.encode({"rid": record_id, **bound})
        client = await type(self)._connection_manager().get_client()
        rows = await _client.query(client, f"UPDATE $rid CONTENT {content};", encoded)
        return rows[0] if isinstance(rows, list) and len(rows) == 1 else rows

    async def _merge_server(
        self,
        tx: Transaction | None,
        server_values: Mapping[str, SurrealFunc],
        extra_vars: Mapping[str, Any] | None,
        data: dict[str, Any],
        refresh: bool = True,
    ) -> Any:
        """Partial update routed through ``UPDATE … SET`` so server functions are evaluated.

        ``UPDATE … SET`` only touches the listed fields, so this keeps ``merge``'s partial
        semantics while letting SurrealDB compute values. The statement returns the updated
        row (``RETURN AFTER`` by default), which syncs the instance — and its emptiness is how
        a missing record is detected, see :meth:`_sync_after_merge`. Only a buffered tx cannot
        tell: nothing runs before commit.

        With ``refresh=False`` the statement asks for ``RETURN NONE`` instead, so the row is
        not sent back at all. The literal kwargs are applied locally, exactly as in a buffered
        transaction. The missing-record detection goes with it: that check *is* the returned
        row.
        """
        sender = self.__class__
        record_id = self._record_id()
        assert record_id is not None  # refused by merge()'s _merge_arguments() (#320)

        # Columns on the wire, Python names in the signal payload and the local apply below.
        # A sub-model dict or instance is assigned whole, its keys those save() writes (#218).
        merged: dict[str, Any] = {**self._columns_for(self._assigned_values(data)), **self._columns_for(server_values)}
        clause, variables = build_set_clause(merged)
        variables["rid"] = record_id
        variables = merge_extra_vars(variables, extra_vars)
        statement = f"UPDATE $rid SET {clause} RETURN NONE;" if not refresh else f"UPDATE $rid SET {clause};"
        update_fields = [*data, *(key for key in server_values if key not in data)]

        has_signals = pre_update.has_handlers(sender) or post_update.has_handlers(sender) or around_update.has_handlers(sender)

        if tx is not None:
            if has_signals:
                await pre_update.send(sender, instance=self, update_fields=update_fields)
            rows = await tx.add(statement, variables)
            # A buffered tx has no row yet, so it syncs like refresh=False: literal kwargs only,
            # server-computed fields stale until a refresh() after commit.
            self._sync_after_merge(rows, tx.is_interactive and refresh, data, server_values)
            if has_signals:
                tx.enqueue_post_commit(lambda: post_update.send(sender, instance=self, update_fields=update_fields))
            return None

        if not has_signals:
            await self._run_update(statement, variables, refresh, data, server_values)
            return None

        await pre_update.send(sender, instance=self, update_fields=update_fields)
        async with around_update.wrap(sender, instance=self, update_fields=update_fields):
            await self._run_update(statement, variables, refresh, data, server_values)
        await post_update.send(sender, instance=self, update_fields=update_fields)
        return None

    @_cache.invalidates("self", refuse=_write_refusals("merge()"), refuse_args=_merge_arguments)
    async def merge(
        self,
        tx: Transaction | None = None,
        server_values: Mapping[str, SurrealFunc] | None = None,
        extra_vars: Mapping[str, Any] | None = None,
        refresh: bool = True,
        **data: Any,
    ) -> Any:
        """
        Partial update of the model instance in the database.

        When ``tx`` is provided, the UPDATE…MERGE statement is buffered onto the
        transaction instead of being executed immediately.

        Note: ``tx``, ``server_values``, ``extra_vars`` and ``refresh`` are reserved keyword
        arguments for this method. A model field literally named like one of them cannot be
        merged by keyword; use a dict-unpacking workaround if needed (no realistic SurrealDB
        column carries those names).

        Emits pre_update, post_update, and around_update signals. In tx mode,
        ``around_update`` is skipped (the write is deferred to commit) and
        ``post_update`` only fires after a successful commit. The instance is resynced from
        the row the ``UPDATE`` itself returns — one round-trip, no follow-up read — and a
        merge that matches no record raises ``SurrealDbError``. A buffered transaction has no
        row yet, so ``data`` is applied to ``self`` directly at buffer time; a rollback will
        therefore leave the instance ahead of the database — caller must treat the instance
        as stale after a failed tx.

        Args:
            tx: Optional transaction the statement is buffered onto.
            server_values: Field name → :class:`~surreal_orm_lite.functions.SurrealFunc`,
                evaluated **by the server**. A server value overrides a ``data`` keyword
                of the same name. Providing it compiles the update as ``UPDATE … SET``
                (still a partial update: unlisted fields are untouched) and the returned
                row syncs the instance, so no extra ``refresh()`` round-trip is needed.
            extra_vars: Extra query variables the expressions reference, bound (never
                interpolated). Requires ``server_values``.
            refresh: ``True`` (default) resyncs the instance from the row the write returns.
                ``False`` compiles the write with ``RETURN NONE``: it still happens, but the
                server sends no row back and only the literal ``data`` is applied locally. Use
                it for fire-and-forget updates such as a presence ping or a counter bump, where
                the row is not worth its bytes.

                **The missing-record check goes with it.** That check *is* the returned row, so
                under ``refresh=False`` a merge against a record that no longer exists is a
                silent no-op instead of a ``SurrealDbError``, and a field computed by
                ``server_values`` keeps its stale value until the next ``refresh()``. Keep the
                default whenever you need to know the write landed.

        Example:
            >>> await user.merge(plan="pro", server_values={"updated_at": SurrealFunc("time::now()")})
            >>> await user.merge(last_seen=now, refresh=False)  # fire-and-forget

        **Sub-models** (#218). A sub-model instance is written as ``save()`` writes it. In a
        sub-model ``dict``, each field may be named by any key a read takes, by its name or by
        the key ``model_dump()`` writes, and goes under the key ``save()`` writes. A value that
        is not an object also removes the keys a read would take before it, so the value read is
        the value merged; ``None`` removes every key of that field. An object is merged into the
        spelling the stored object already uses, chosen by the server, so no stored key is lost.
        A field named twice raises ``ValueError``. With ``server_values`` the field is assigned
        whole (``SET``), as before, with the keys ``save()`` writes. A model whose sub-models
        read and write their fields by name only sends ``data`` as given.

        **Rich fields** (#221). A ``str`` given for a top-level ``datetime``, ``date``, ``timedelta``,
        ``Duration``, ``Decimal``, ``UUID`` or ``Range[T]`` field (also ``X | None`` and ``Annotated``) is
        validated as that type alone and written, then held by the instance, as the native value, with or
        without ``refresh``, ``server_values`` or ``tx``: ``merge(at="2026-01-01T00:00:00Z")`` stores a
        ``datetime``. Every other value is sent as given (:meth:`_typed_keywords`).

        A computed field or an edge endpoint in ``data`` (``ValueError``), a ``str`` a rich field
        cannot read (``ValueError`` naming the field), an invalid ``server_values``/``extra_vars``
        pair (``ValueError``/``TypeError``), a computed field or an endpoint in ``server_values``
        (``ValueError``) and a missing id (``SurrealDbError``) are refused in this order, before any
        signal or request and before the model's table is noted on ``tx``, which a refused call
        leaves as it was (#320).
        """
        # A str given for a rich field is written as that field's type, and held by the instance (#221).
        data = self._typed_keywords(data, "merge()")
        if server_values:
            return await self._merge_server(tx, server_values, extra_vars, data, refresh)

        sender = self.__class__
        data_set = dict(data.items())
        # Keyword arguments name Python fields; the MERGE payload names columns. Everything
        # that stays on this side of the wire — signals, the local apply — keeps `data_set`.
        # Sub-model keys follow save() and the stored spelling (#218), before any signal.
        merge_content, bound = self._merge_content(data_set)
        record_id = self._record_id()
        assert record_id is not None  # refused by _merge_arguments() (#320)

        has_signals = pre_update.has_handlers(sender) or post_update.has_handlers(sender) or around_update.has_handlers(sender)

        if tx is not None:
            update_fields = list(data_set.keys())
            if has_signals:
                await pre_update.send(sender, instance=self, update_fields=update_fields)
            statement = f"UPDATE $rid MERGE {merge_content};" if refresh else f"UPDATE $rid MERGE {merge_content} RETURN NONE;"
            rows = await tx.add(statement, {"rid": record_id, **bound})
            self._sync_after_merge(rows, tx.is_interactive and refresh, data_set, {})
            if has_signals:
                tx.enqueue_post_commit(lambda: post_update.send(sender, instance=self, update_fields=update_fields))
            return None

        if not has_signals:
            await self._merge_native(record_id, merge_content, bound, data_set, refresh)
            return

        update_fields = list(data_set.keys())
        await pre_update.send(sender, instance=self, update_fields=update_fields)

        async with around_update.wrap(sender, instance=self, update_fields=update_fields):
            await self._merge_native(record_id, merge_content, bound, data_set, refresh)

        await post_update.send(sender, instance=self, update_fields=update_fields)

    # ==================== Patch & atomic operations ====================

    @_cache.invalidates("self", refuse=_write_refusals("patch()"), refuse_args=_patch_arguments)
    async def patch(self, operations: list[dict[str, Any]], tx: Transaction | None = None) -> Self:
        """Apply a JSON Patch (RFC 6902) to this record.

        Backed by the SDK's native ``patch()`` (``UPDATE rid PATCH $data``). ``operations`` is
        a list of op dicts, e.g. ``{"op": "replace", "path": "/age", "value": 26}``. Requires
        an explicit id.

        Non-transactional and interactive-tx (3.x) calls apply the server's returned row to
        ``self``. In a buffered transaction (HTTP / SurrealDB 2.6.x) the result is unknown
        until commit, so ``self`` is left stale — treat the instance as needing ``refresh()``
        (same caveat as ``merge(tx=)``).

        Unlike ``merge``/``save`` this emits NO signals: it is a low-level atomic primitive.
        ``operations`` is validated then bound as data, never string-interpolated. Pointers may
        name a field either way — ``/password`` or its column ``/password_hash`` — and are
        rewritten to the column before they are sent. Invalid operations (``ValueError``), a
        computed field or an edge endpoint they write (``ValueError``) and a missing id
        (``SurrealDbError``) are refused in this order, before any request and before the model's
        table is noted on ``tx``, which a refused call leaves as it was (#320).
        """
        operations = self._columns_for_patch(operations)
        record_id = self._record_id()
        assert record_id is not None  # refused by _patch_arguments() (#320)
        if tx is not None:
            rows = await tx.add("UPDATE $rid PATCH $data;", {"rid": record_id, "data": operations})
            self._apply_record(rows)  # interactive: applies; buffered: add() returns None → no-op (stale)
            return self
        encoded = _encoding.encode(operations)  # issue #325: refused before any client is asked for
        client = await type(self)._connection_manager().get_client()
        record = await _client.patch(client, record_id, encoded)
        self._apply_record(record)
        return self

    async def _atomic_update(self, set_expr: str, variables: dict[str, Any], tx: Transaction | None) -> Self:
        """Run ``UPDATE $rid SET <set_expr>`` atomically and sync ``self`` with the result.

        Shared by the atomic helpers. ``$rid`` and every value in ``variables`` are bound
        (robust for any id type; anti-injection); only the validated ``set_expr`` is inlined.
        Non-tx and interactive-tx apply the returned row to ``self``; a buffered tx leaves
        ``self`` stale (the new value is computed server-side, unknown until commit).
        Each helper refuses a materialized view (v0.32.0) and a snapshot (v0.26.0) under its own
        name through its ``invalidates(refuse=…)`` (#315), then its arguments — the amount, the
        field, the values — and a missing id through its ``invalidates(refuse_args=…)``
        (:func:`_atomic_arguments`, #320), all before its table is noted on the transaction or put
        in flight.
        """
        record_id = self._record_id()
        assert record_id is not None  # refused by the helper's _atomic_arguments() (#320)
        vars_: dict[str, Any] = {"rid": record_id, **variables}
        statement = f"UPDATE $rid SET {set_expr};"
        if tx is not None:
            rows = await tx.add(statement, vars_)
            self._apply_record(rows)
            return self
        encoded = _encoding.encode(vars_)  # issue #325: refused before any client is asked for
        client = await type(self)._connection_manager().get_client()
        rows = await _client.query(client, statement, encoded)
        self._apply_record(rows)
        return self

    @_cache.invalidates("self", refuse=_write_refusals("atomic_append()"), refuse_args=_atomic_arguments())
    async def atomic_append(self, field: str, value: Any, tx: Transaction | None = None) -> Self:
        """Atomically append ``value`` to an array ``field`` (duplicates allowed).

        Compiled to ``array::append`` — identical on SurrealDB 2.6.x and 3.x. For set
        semantics (skip if already present) use :meth:`atomic_set_add`. Emits no signals.
        """
        column = self._validate_atomic_field(field)
        return await self._atomic_update(f"{column} = array::append({column}, $value)", {"value": value}, tx)

    @_cache.invalidates("self", refuse=_write_refusals("atomic_remove()"), refuse_args=_atomic_arguments())
    async def atomic_remove(self, field: str, value: Any, tx: Transaction | None = None) -> Self:
        """Atomically remove ALL occurrences of ``value`` from an array ``field``.

        Compiled to ``array::complement`` — removes every occurrence, identical on 2.6.x and
        3.x. (The ``-=`` operator is deliberately NOT used: it removes all occurrences on 3.x
        but only the first on 2.6.x.) Emits no signals.
        """
        column = self._validate_atomic_field(field)
        return await self._atomic_update(f"{column} = array::complement({column}, [$value])", {"value": value}, tx)

    @_cache.invalidates("self", refuse=_write_refusals("atomic_set_add()"), refuse_args=_atomic_arguments())
    async def atomic_set_add(self, field: str, value: Any, tx: Transaction | None = None) -> Self:
        """Atomically add ``value`` to an array ``field`` only if not already present.

        Compiled to ``array::add`` (set semantics) — identical on 2.6.x and 3.x. (NOT the
        ``+=`` operator, which appends duplicates on both server lines.) Emits no signals.
        """
        column = self._validate_atomic_field(field)
        return await self._atomic_update(f"{column} = array::add({column}, $value)", {"value": value}, tx)

    @_cache.invalidates("self", refuse=_write_refusals("atomic_increment()"), refuse_args=_atomic_arguments(amount=True))
    async def atomic_increment(self, field: str, amount: Decimal | int | float = 1, tx: Transaction | None = None) -> Self:
        """Atomically add ``amount`` (default 1) to a numeric ``field``.

        Compiled to ``{field} += $amount`` — identical on 2.6.x and 3.x. Pass a negative
        ``amount`` to decrement. ``amount`` may be a ``decimal.Decimal`` for exact arithmetic
        (the value is bound, not interpolated); adding a ``Decimal`` to an int/float field
        coerces the stored field to SurrealDB ``decimal``. The instance then holds the value a
        read gives (#261): a ``float`` field a ``float``, whose rounding a later ``update()``
        writes back, so declare the field ``Decimal`` to keep the exact sum. Emits no signals.

        A duration amount raises ``TypeError`` (v0.23.0): SurrealDB 2.x ignores ``+=`` with a
        duration.
        """
        column = self._validate_atomic_field(field)
        return await self._atomic_update(f"{column} += $amount", {"amount": amount}, tx)

    @staticmethod
    def _as_value_list(values: Any) -> list[Any]:
        """Coerce a ``*_many`` argument to a list, rejecting scalars (incl. str) with a clear error."""
        if isinstance(values, list):
            return values
        if isinstance(values, tuple):
            return list(values)
        raise ValueError(f"values must be a list of items, got {type(values).__name__}")

    @_cache.invalidates("self", refuse=_write_refusals("atomic_append_many()"), refuse_args=_atomic_arguments(values=True))
    async def atomic_append_many(self, field: str, values: list[Any], tx: Transaction | None = None) -> Self:
        """Atomically append every element of ``values`` to an array ``field`` (duplicates allowed).

        The list-valued counterpart of :meth:`atomic_append` — one round-trip instead of N.
        Compiled to ``array::concat`` (NOT ``array::append``, which would nest the list as a
        single element) — identical on 2.6.x and 3.x. An empty ``values`` is a safe no-op.
        Emits no signals.
        """
        column = self._validate_atomic_field(field)
        return await self._atomic_update(
            f"{column} = array::concat({column}, $values)",
            {"values": self._as_value_list(values)},
            tx,
        )

    @_cache.invalidates("self", refuse=_write_refusals("atomic_set_add_many()"), refuse_args=_atomic_arguments(values=True))
    async def atomic_set_add_many(self, field: str, values: list[Any], tx: Transaction | None = None) -> Self:
        """Atomically add every element of ``values`` to an array ``field``, skipping any already present.

        The list-valued counterpart of :meth:`atomic_set_add` (set semantics; duplicates in
        ``values`` are also collapsed). Compiled to ``array::add`` — identical on 2.6.x and 3.x.
        An empty ``values`` is a safe no-op. Emits no signals.
        """
        column = self._validate_atomic_field(field)
        return await self._atomic_update(
            f"{column} = array::add({column}, $values)",
            {"values": self._as_value_list(values)},
            tx,
        )

    @_cache.invalidates("self", refuse=_write_refusals("atomic_remove_many()"), refuse_args=_atomic_arguments(values=True))
    async def atomic_remove_many(self, field: str, values: list[Any], tx: Transaction | None = None) -> Self:
        """Atomically remove ALL occurrences of every element of ``values`` from an array ``field``.

        The list-valued counterpart of :meth:`atomic_remove`. Compiled to ``array::complement``
        — identical on 2.6.x and 3.x. An empty ``values`` is a safe no-op. Emits no signals.
        """
        column = self._validate_atomic_field(field)
        return await self._atomic_update(
            f"{column} = array::complement({column}, $values)",
            {"values": self._as_value_list(values)},
            tx,
        )

    @_cache.invalidates("self", deletes=True, refuse=_write_refusals("delete()"), refuse_args=_delete_arguments)
    async def delete(self, tx: Transaction | None = None) -> None:
        """
        Delete the model instance from the database.

        When ``tx`` is provided, the DELETE statement is buffered onto the
        transaction instead of being executed immediately. The record id is bound
        (``$rid``), never written into the statement, so every id shape works —
        an array id such as ``follows:[User:alice, User:bob]`` included.

        Emits pre_delete, post_delete, and around_delete signals. In tx mode,
        ``around_delete`` is skipped (the write is deferred to commit) and
        ``post_delete`` only fires after a successful commit.

        An instance without an id raises ``SurrealDbError`` before any signal or request, and
        before the model's table is noted on ``tx``, which it leaves as it was (#320).
        """
        sender = self.__class__
        record_id = self._record_id()
        assert record_id is not None  # refused by _delete_arguments() (#320)

        has_signals = pre_delete.has_handlers(sender) or post_delete.has_handlers(sender) or around_delete.has_handlers(sender)

        if tx is not None:
            if not has_signals:
                await tx.add("DELETE $rid;", {"rid": record_id})
                return None
            await pre_delete.send(sender, instance=self)
            await tx.add("DELETE $rid;", {"rid": record_id})
            tx.enqueue_post_commit(lambda: post_delete.send(sender, instance=self))
            return None

        client = await type(self)._connection_manager().get_client()

        # Record delete() is STRICT: a missing record is an error on every server
        # version. SurrealDB 2.x returns falsy; 3.x raises NotFoundError. Both map
        # to SurrealDbError (preserves the existing "not found" contract).
        if not has_signals:
            try:
                deleted = await _client.delete(client, record_id)
            except NotFoundError as e:
                raise SurrealDbError(f"Can't delete Record id -> '{record_id}' not found!") from e
            if not deleted:
                raise SurrealDbError(f"Can't delete Record id -> '{record_id}' not found!")
            logger.info(f"Record deleted -> {deleted}.")
            return

        await pre_delete.send(sender, instance=self)

        async with around_delete.wrap(sender, instance=self):
            try:
                deleted = await _client.delete(client, record_id)
            except NotFoundError as e:
                raise SurrealDbError(f"Can't delete Record id -> '{record_id}' not found!") from e

            if not deleted:
                raise SurrealDbError(f"Can't delete Record id -> '{record_id}' not found!")

        await post_delete.send(sender, instance=self)

        logger.info(f"Record deleted -> {deleted}.")

    @model_validator(mode="after")
    def check_config(self) -> Self:
        """
        Check the model configuration.
        """

        if not self.get_index_primary_key() and not hasattr(self, "id"):
            raise SurrealDbError(  # pragma: no cover
                "Can't create model, the model needs either 'id' field or primary_key in 'model_config'."
            )

        return self

    # ==================== Relations & Graph ====================

    @staticmethod
    def _check_thing_table(record_id: RecordID) -> None:
        """Refuse a ``RecordID`` whose table name is not an identifier, before it becomes text.

        Raises:
            ValueError: the table name is not an identifier (letters, digits, underscores; not
                starting with a digit).
        """
        if not isinstance(record_id.table_name, str) or not VALID_ALIAS_PATTERN.fullmatch(record_id.table_name):
            raise ValueError(
                f"Invalid record identifier: table name {record_id.table_name!r} must be an identifier "
                "(letters, digits, underscores; not starting with a digit)."
            )

    def _get_thing(self) -> str:
        """Return the ``table:id`` text of this instance.

        The ORM's own graph statements bind the record id instead (:meth:`_graph_source`); this
        text form is kept for code that reads it. A ``RecordID`` id must name an identifier table.
        """
        id_val = self.get_id()
        if id_val is None:
            raise SurrealDbError("Cannot use relations on an unsaved model (no id).")
        if isinstance(id_val, RecordID):
            # A RecordID from the DB is already typed; its string form may contain SurrealQL
            # escaping (e.g. "Table:⟨1⟩") which validate_thing intentionally rejects. The SDK's
            # string form does not escape the table name, though, so that one is checked.
            self._check_thing_table(id_val)
            return str(id_val)
        table = self.get_table_name()
        validate_thing(f"{table}:{id_val}")
        # save() stores a str id as a *string* record id, but an unquoted digit run in
        # SurrealQL is an integer one — so `M:1` addressed a record the ORM never wrote, and
        # every relation built from this thing silently pointed at nothing. format_record_id
        # keys off the value's Python type, so `id: int` keeps the integer form that
        # _record_id() (and therefore save()) uses (issue #156).
        return f"{table}:{format_record_id(id_val)}"

    @staticmethod
    def _resolve_target_thing(target: "BaseSurrealModel | str | RecordID") -> str:
        """Resolve a target to a ``table:id`` string.

        A ``"table:id"`` string is quoted by the same rule as a model's own id, so
        ``M:1`` and ``M(id="1")`` name the same record; pass a ``RecordID`` (or the model
        instance) to target an integer record id. An id already written backtick-quoted is kept
        verbatim. A ``RecordID`` must name an identifier table. ``relate()`` binds its target
        instead (:meth:`_graph_target`); this text form is kept for code that reads it.
        """
        if isinstance(target, RecordID):
            BaseSurrealModel._check_thing_table(target)
            return f"{target.table_name}:{format_record_id(target.id)}"
        if isinstance(target, str):
            validate_thing(target)
            table, _, raw_id = target.partition(":")
            if raw_id.startswith("`"):
                return target
            return f"{table}:{format_record_id(raw_id)}"
        if isinstance(target, BaseSurrealModel):
            return target._get_thing()
        raise TypeError(f"target must be a BaseSurrealModel instance or 'table:id' string, got {type(target).__name__}")

    @staticmethod
    def _edge_name(edge: object) -> str:
        """Return the edge table an ``edge`` argument names (v0.22.0).

        An edge model class names its ``get_table_name()`` (an identifier, checked when the class
        was defined); a string passes :func:`~surreal_orm_lite.utils.validate_edge_name` and is
        returned as is. Shared by ``relate()`` and the graph helpers, so they all refuse the same
        arguments the same way, before any call.

        Raises:
            TypeError: a model class that is not an edge model, or anything that is neither a
                class nor a string.
            ValueError: a string that is not a valid edge name.
        """
        if isinstance(edge, str):
            validate_edge_name(edge)
            return edge
        if isinstance(edge, type) and issubclass(edge, BaseSurrealModel):
            if not edge.__surreal_edge__:
                raise TypeError(
                    f"{edge.__name__} is not an edge model: subclass BaseSurrealEdge, or pass the edge table name as a string."
                )
            return edge.get_table_name()
        raise TypeError(f"edge must be an edge model class or an edge table name, got {type(edge).__name__}")

    def _graph_source(self) -> RecordID:
        """Return this record's id, bound as the source of a graph statement (v0.22.0).

        Bound, never interpolated, so the id needs no identifier check: a node saved as
        ``joe@x.com`` relates like it saves.

        Raises:
            SurrealDbError: the instance has no id yet.
        """
        record_id = self._record_id()
        if record_id is None:
            raise SurrealDbError("Cannot use relations on an unsaved model (no id).")
        return record_id

    @staticmethod
    def _graph_target(target: object) -> RecordID:
        """Return the record id a graph ``target`` names, to bind (v0.22.0).

        A model instance gives its record id (an unsaved one raises), a ``RecordID`` is returned
        as is, and a ``"table:id"`` string is read by
        :func:`~surreal_orm_lite.utils.coerce_endpoint` — the rule of the edge endpoints, so
        ``"M:1"`` names the string id ``"1"``, as ``M(id="1")`` does, and ``"M:`a-b`"`` the id
        ``a-b``. A string without ``:`` is refused.

        Raises:
            SurrealDbError: an unsaved instance.
            ValueError: a malformed ``"table:id"`` string.
            TypeError: any other type.
        """
        if isinstance(target, BaseSurrealModel):
            return target._graph_source()
        if isinstance(target, RecordID):
            return target
        if isinstance(target, str):
            return coerce_endpoint(target)
        raise TypeError(
            f"target must be a BaseSurrealModel instance, a RecordID or a 'table:id' string, got {type(target).__name__}"
        )

    @staticmethod
    def _merge_edge_fields(
        data: Mapping[str, Any] | None,
        edge_data: Mapping[str, Any],
        to_name: Callable[[str], str],
    ) -> dict[str, Any]:
        """Merge ``relate()``'s ``data=`` with its keyword edge fields (v0.22.0).

        ``to_name`` reads a key as the field it names: ``to_py_field`` on the typed path, so a
        column alias (``memo``) and its Python name (``note``) are the same field, and the
        identity on the string path. Every later check runs on the merged mapping.

        Raises:
            TypeError: a field given both in ``data=`` and as a keyword argument.
        """
        given = dict(data or {})
        both = {to_name(key) for key in given} & {to_name(key) for key in edge_data}
        if both:
            raise TypeError(
                f"relate() got edge field(s) {sorted(both)} both in data= and as keyword arguments; pass each one once."
            )
        return {**given, **edge_data}

    @overload
    async def relate(
        self,
        edge: type[_E],
        target: "BaseSurrealModel | RecordID | str",
        reverse: bool = False,
        tx: Transaction | None = None,
        *,
        data: Mapping[str, Any] | None = None,
        **edge_data: Any,
    ) -> _E: ...

    @overload
    async def relate(
        self,
        edge: str,
        target: "BaseSurrealModel | RecordID | str",
        reverse: bool = False,
        tx: Transaction | None = None,
        *,
        data: Mapping[str, Any] | None = None,
        **edge_data: Any,
    ) -> list[dict[str, Any]]: ...

    @_cache.invalidates("edge", refuse=_write_refusals("relate()", view=False))
    async def relate(
        self,
        edge: "str | type[BaseSurrealEdge]",
        target: "BaseSurrealModel | RecordID | str",
        reverse: bool = False,
        tx: Transaction | None = None,
        *,
        data: Mapping[str, Any] | None = None,
        **edge_data: Any,
    ) -> "BaseSurrealEdge | list[dict[str, Any]]":
        """
        Create a graph relation (an edge) between this record and the target.

        ``edge`` is an edge model class or an edge table name:

        - **An edge model class** (a :class:`~surreal_orm_lite.edge.BaseSurrealEdge` subclass,
          v0.22.0) — the edge is validated, created through the edge's ``save()``
          (``INSERT RELATION``, the ``save`` signals) and returned, typed: ``id`` is the
          server's ``RecordID``, ``in_``/``out`` the two records. The edge fields may not name
          an endpoint (``in``/``in_``/``out``), a computed field or a field the model does not
          declare (unless it sets ``extra="allow"``); this is checked before any call. A
          ``server_fields`` field named there is written instead of being left to the server.
        - **An edge table name** — the v0.6.0 ``RELATE`` (any target table), the edge fields
          written with ``SET``; returns the rows the database sent back. Since v0.33.0 a refusal
          by the server outside a transaction raises the ORM's errors, as the typed form does,
          with the SDK's error as their ``__cause__`` (it raised the SDK's ``ServerError`` before).

        In both forms the source and the target are bound as record ids (only the edge name and
        the field names are written into the statement), so a node saved with an id such as
        ``joe@x.com`` relates like it saves.

        Parameters follow the full SurrealDB-ORM's order, each by position or by keyword:
        ``relate(edge, target, reverse, tx)`` is ``relate(edge, target, reverse=…, tx=…)``.
        ``data`` is keyword-only. Edge fields go in ``data=`` (lite spelling) or as keyword
        arguments (full ORM spelling), or both: a field given both ways is a ``TypeError``. A
        field named like a parameter of this method — ``self``, ``edge``, ``target``,
        ``data``, ``reverse`` or ``tx`` — cannot be a keyword argument (Python binds it to
        the parameter): pass it in ``data=`` (``data={"reverse": True}``).

        Args:
            edge: An edge model class, or the relation/edge table name (e.g. ``"follows"``).
            target: A saved model instance, a ``RecordID`` or a ``"table:id"`` string.
            reverse: ``False`` (default) relates ``self -> edge -> target``; ``True`` relates
                ``target -> edge -> self`` (the typed edge's ``in_`` is then the target).
            tx: Optional transaction. On an interactive one (WebSocket + SurrealDB 3.x) the
                edge is written at once and comes back as usual; on a buffered one it is
                written at commit: the typed form returns the edge with ``id`` ``None``, the
                string form ``[]``.
            data: Optional fields stored on the edge.
            **edge_data: More fields stored on the edge, merged with ``data``.

        Returns:
            The created edge (edge model class), or the created relation rows (table name).

        Raises:
            TypeError: ``edge`` is a model class that is not an edge model, or neither a class
                nor a string; ``target`` is of another type; a field is given both in ``data``
                and as a keyword argument.
            ValueError: a malformed name or ``"table:id"`` string; the fields name an endpoint
                or a computed field (typed form).
            SurrealDbError: an unsaved source or target; the fields name an undeclared field
                (typed form); the write is refused — an endpoint outside the table's ``TYPE
                RELATION IN … OUT …``, a ``UNIQUE`` index duplicate, a ``TYPE NORMAL`` table (both
                forms; the string form since v0.33.0) —; this record was read with ``as_of()`` (a
                read-only snapshot, v0.26.0); this record, a model target or the edge model run on
                two connections (v0.29.0: a relation is stored in one database), before any request
                or signal.
            SurrealDbNotFoundError: an endpoint of an ``ENFORCED`` relation does not exist (the
                string form too, since v0.33.0). It is a ``SurrealDbError``.
            pydantic.ValidationError: the fields are invalid for the edge model (nothing
                written).

        Example::

            edge = await user.relate(Purchased, product, quantity=2)  # -> Purchased
            edge = await user.relate(Purchased, product, data={"quantity": 2})  # lite spelling
            await user.relate("follows", other_user, since="2025-01-01")
            await table.relate("created", creator, reverse=True)  # creator -> created -> table
            await table.relate("created", creator, True)  # same call, the full ORM's order
            async with SurrealDBConnectionManager.transaction() as tx:
                await user.relate(Follows, other_user, tx=tx)
        """
        self._check_relation("relate", self._model_of(target), self._edge_model(edge))
        if isinstance(edge, type) and issubclass(edge, BaseSurrealModel) and edge.__surreal_edge__:
            fields = self._merge_edge_fields(data, edge_data, edge.to_py_field)
            return await self._relate_typed(edge, target, fields, reverse, tx)

        edge_name = self._edge_name(edge)
        fields = self._merge_edge_fields(data, edge_data, str)  # a column name is the field name
        # Both record ids are bound, as in the typed form and the other graph helpers: only the
        # validated edge name and field names are written into the statement.
        variables: dict[str, Any] = {"src": self._graph_source(), "dst": self._graph_target(target)}
        start, end = ("$dst", "$src") if reverse else ("$src", "$dst")

        set_parts: list[str] = []
        for i, (key, value) in enumerate(fields.items()):
            validate_field_name(key, "relation data field")
            var_name = f"_rd{i}"
            set_parts.append(f"{key} = ${var_name}")
            variables[var_name] = value
        set_clause = (" SET " + ", ".join(set_parts)) if set_parts else ""
        query = f"RELATE {start}->{edge_name}->{end}{set_clause};"

        if tx is not None:
            rows = await tx.add(query, variables)
            return rows if isinstance(rows, list) else []

        encoded = _encoding.encode(variables)  # issue #325: refused before any client is asked for
        client = await type(self)._connection_manager().get_client()
        try:
            result = await _client.query(client, query, encoded)
        except ServerError as exc:
            # The rule of every edge creation (v0.33.0): the ORM's error, the SDK's as its cause.
            raise edge_write_error(exc) from exc
        return result if isinstance(result, list) else []

    async def _relate_typed(
        self,
        edge: type[_E],
        target: object,
        fields: Mapping[str, Any],
        reverse: bool,
        tx: Transaction | None,
    ) -> _E:
        """``relate(EdgeModel, …)``: validate, create through the edge's ``save()``, return it.

        Every check runs before any call: the source and the target (bound as record ids), then
        ``fields`` — keys in either vocabulary (Python name or column), translated to Python
        names — and the model's own validation. ``reverse`` swaps the endpoints.
        """
        source = self._graph_source()
        destination = self._graph_target(target)
        names = [edge.to_py_field(key) for key in fields]
        endpoints = [key for key, name in zip(fields, names, strict=True) if name in edge._write_protected_fields()]
        if endpoints:
            raise ValueError(
                f"relate(): `in`/`out` are the endpoints of edge `{edge.__name__}`: relate() takes them from "
                f"this record and the target, so its edge fields cannot name them (got {', '.join(endpoints)})."
            )
        edge._reject_computed_writes(names, "relate()")
        edge._reject_undeclared_writes(names)
        start, end = (destination, source) if reverse else (source, destination)
        instance = edge.model_validate({**fields, "in": start, "out": end})
        return await instance._save_naming(names, tx=tx)

    def _check_relation(self, method: str, *models: type | None) -> None:
        """Refuse the relation helper *method* when *models* run on another connection than this record (v0.29.0).

        *models* are the target's model, the edge model and ``model_class``, in the order the error names them;
        ``None`` (a ``RecordID`` or ``"table:id"`` target, an edge table name) is skipped. Connection names are
        compared, before any signal or request.

        :raises SurrealDbError: two connections (``routing.check_same_connection()``).
        """
        others = [model for model in models if model is not None]
        if others:
            check_same_connection(f"{type(self).__name__}.{method}()", type(self), *others)

    @staticmethod
    def _model_of(target: object) -> type | None:
        """The model of a relation target that is a model instance, else ``None`` (a ``RecordID``, a string)."""
        return type(target) if isinstance(target, BaseSurrealModel) else None

    @staticmethod
    def _edge_model(edge: object) -> type | None:
        """*edge* when it is an edge model class, else ``None`` (an edge table name, or a value refused later)."""
        if isinstance(edge, type) and issubclass(edge, BaseSurrealModel) and edge.__surreal_edge__:
            return edge
        return None

    @staticmethod
    def _edge_names(edge: object) -> list[str]:
        """The edge tables a ``remove_all_relations()`` argument names (v0.22.0).

        A ``list`` or ``tuple`` names each of its items (de-duplicated, in order), anything else
        one edge; every item goes through :meth:`_edge_name`.

        Raises:
            ValueError: an empty list or tuple, or an invalid edge name.
            TypeError: an item that is neither an edge model class nor a string.
        """
        if isinstance(edge, (list, tuple)):
            names = list(dict.fromkeys(BaseSurrealModel._edge_name(item) for item in edge))
            if not names:
                raise ValueError("remove_all_relations() needs at least one edge")
            return names
        return [BaseSurrealModel._edge_name(edge)]

    @staticmethod
    def _check_direction(direction: str) -> None:
        """Refuse a graph direction other than ``"out"``, ``"in"`` or ``"both"``."""
        if direction not in ("out", "in", "both"):
            raise ValueError(f"direction must be 'out', 'in', or 'both', got '{direction}'")

    @classmethod
    async def _run_graph_delete(cls, statement: str, variables: dict[str, Any], tx: Transaction | None) -> None:
        """Run a graph-path ``DELETE`` now, on this model's connection, or queue it on ``tx``.

        Outside a transaction a ``NotFoundError`` is a silent no-op (the v0.7.0 contract: on 3.x
        it is only raised for a source record whose own table does not exist). Inside one the
        transaction layer's errors apply, so such a statement fails the transaction.
        """
        if tx is not None:
            await tx.add(statement, variables)
            return
        encoded = _encoding.encode(variables)  # issue #325: refused before any client is asked for
        client = await cls._connection_manager().get_client()
        with contextlib.suppress(NotFoundError):
            await _client.query(client, statement, encoded)

    @_cache.invalidates("edge", refuse=_write_refusals("remove_relation()", view=False))
    async def remove_relation(
        self,
        edge: "str | type[BaseSurrealEdge]",
        target: "BaseSurrealModel | RecordID | str",
        reverse: bool = False,
        tx: Transaction | None = None,
    ) -> None:
        """
        Remove the relations of one edge table between this record and the target.

        Parameters follow the full SurrealDB-ORM's order, each by position or by keyword:
        ``remove_relation(edge, target, reverse, tx)`` is
        ``remove_relation(edge, target, reverse=…, tx=…)``.

        The statement is a graph-path ``DELETE`` with bound record ids
        (``DELETE $src->edge WHERE out = $dst``): it removes exactly the edges graph traversal
        sees — a plain record that merely carries ``in``/``out`` fields is not an edge and is
        not matched. An edge table that was never created is a no-op, also in a transaction.

        ``target`` is one of:

        - a saved model instance, a ``RecordID`` or a ``"table:id"`` string — that record;
        - a **bare record id** (a string without ``:``, e.g. ``"abc123"``) — bound verbatim and
          compared **as a string** with the id of the edge's ``out`` (``in`` with
          ``reverse=True``), so it matches that id in **any** table linked through the edge
          table (``Player:abc123`` and ``Bot:abc123`` alike) and never an integer record id
          (``"7"`` does not match ``Player:7``). Pass the instance or a ``RecordID`` to pin the
          table or to reach an integer id. An empty or blank string raises ``ValueError``.

        Args:
            edge: An edge model class, or the relation/edge table name.
            target: The other record, as above.
            reverse: ``False`` (default) removes ``self -> edge -> target``; ``True`` removes
                ``target -> edge -> self``.
            tx: Optional transaction. On an interactive one (WebSocket + SurrealDB 3.x) the
                statement runs now: the removal is visible to ``objects(tx=)`` reads and a
                rollback restores the edges. On a buffered one (2.x, or HTTP) it is queued,
                applied at commit and rolled back with the batch. Inside a transaction, a source
                record whose own table does not exist fails the statement on 3.x (and so the
                transaction); outside one it is a silent no-op.

        Raises:
            TypeError: ``edge`` is not an edge model class or a string; ``target`` is of
                another type.
            ValueError: an invalid edge name, a malformed ``"table:id"`` string, or an empty or
                blank target.
            SurrealDbError: an unsaved source or target; this record was read with ``as_of()`` (a
                read-only snapshot, v0.26.0); this record, a model target or the edge model run on two
                connections (v0.29.0), before any request.

        Example::

            await user.remove_relation("follows", other_user)
            await user.remove_relation(Follows, "User:bob")
            await table.remove_relation("created", creator, reverse=True)  # creator -> table
            await table.remove_relation("created", creator, True)  # same call, positional
            await table.remove_relation("has_player", "abc123")  # bare id, any table
            async with SurrealDBConnectionManager.transaction() as tx:
                await user.remove_relation(Follows, other_user, tx=tx)
        """
        self._check_relation("remove_relation", self._model_of(target), self._edge_model(edge))
        edge_name = self._edge_name(edge)
        source = self._graph_source()
        arrow, column = ("<-", "in") if reverse else ("->", "out")
        if isinstance(target, str) and ":" not in target:
            if not target.strip():
                raise ValueError(
                    "remove_relation() target must not be empty or blank: pass a model instance, a RecordID, "
                    "a 'table:id' string or a bare record id."
                )
            statement = f"DELETE $src{arrow}{edge_name} WHERE record::id({column}) = $id;"
            variables: dict[str, Any] = {"src": source, "id": target}
        else:
            statement = f"DELETE $src{arrow}{edge_name} WHERE {column} = $dst;"
            variables = {"src": source, "dst": self._graph_target(target)}
        await self._run_graph_delete(statement, variables, tx)

    @_cache.invalidates("edge", refuse=_write_refusals("remove_all_relations()", view=False))
    async def remove_all_relations(
        self,
        edge: "str | type[BaseSurrealEdge] | Sequence[str | type[BaseSurrealEdge]]",
        direction: str = "out",
        tx: Transaction | None = None,
    ) -> None:
        """
        Remove every relation of the given edge table(s) from and/or to this record.

        Parameters follow the full SurrealDB-ORM's order, each by position or by keyword:
        ``remove_all_relations(edge, direction, tx)`` is
        ``remove_all_relations(edge, direction=…, tx=…)``.

        One graph-path ``DELETE`` with a bound record id (``DELETE $src->(e1, e2)``): it removes
        exactly the edges graph traversal sees — a plain record that merely carries
        ``in``/``out`` fields is not an edge and is not matched — a self-loop once, and an edge
        table that was never created is a no-op, also in a transaction.

        Args:
            edge: An edge model class or an edge table name, or a list (or tuple) of them.
            direction: ``"out"`` removes outgoing relations (default), ``"in"`` incoming ones,
                ``"both"`` every relation involving this record.
            tx: Optional transaction. On an interactive one (WebSocket + SurrealDB 3.x) the
                statement runs now: the removal is visible to ``objects(tx=)`` reads and a
                rollback restores the edges. On a buffered one (2.x, or HTTP) it is queued,
                applied at commit and rolled back with the batch. Inside a transaction, a source
                record whose own table does not exist fails the statement on 3.x (and so the
                transaction); outside one it is a silent no-op.

        Raises:
            ValueError: an invalid direction or edge name, or an empty list.
            TypeError: an edge that is neither an edge model class nor a string.
            SurrealDbError: an unsaved record, or one read with ``as_of()`` (a read-only snapshot,
                v0.26.0); an edge model of another connection than this record's (v0.29.0), before any
                request.

        Example::

            await user.remove_all_relations("follows", direction="out")
            await user.remove_all_relations(Follows, "both")  # positional direction
            await table.remove_all_relations(["has_player", HasAction, "has_state"])
            async with SurrealDBConnectionManager.transaction() as tx:
                await user.remove_all_relations(["likes", "blocks"], direction="both", tx=tx)
        """
        self._check_direction(direction)
        edges = edge if isinstance(edge, (list, tuple)) else (edge,)
        self._check_relation("remove_all_relations", *(self._edge_model(item) for item in edges))
        names = ", ".join(self._edge_names(edge))
        source = self._graph_source()
        paths = {"out": f"$src->({names})", "in": f"$src<-({names})", "both": f"$src->({names}), $src<-({names})"}
        await self._run_graph_delete(f"DELETE {paths[direction]};", {"src": source}, tx)

    async def get_related(
        self,
        edge: "str | type[BaseSurrealEdge]",
        direction: str = "out",
        model_class: type["BaseSurrealModel"] | None = None,
    ) -> list[Any]:
        """
        Get related records through a relation edge.

        Parameters follow the full SurrealDB-ORM's order, each by position or by keyword:
        ``get_related(edge, direction, model_class)`` is
        ``get_related(edge, direction=…, model_class=…)``.

        Args:
            edge: An edge model class, or the relation/edge table name.
            direction: ``"out"`` for outgoing relations (default), ``"in"`` for incoming ones,
                ``"both"`` for the out-neighbours followed by the in-neighbours (one query; a
                neighbour linked by k edges appears k times, this record only through a
                self-loop, once per direction; the order inside each group is unspecified).
            model_class: Optional model class to deserialize results into.

        Returns:
            A list of related records: model instances if ``model_class`` is given, otherwise
            the neighbours' record ids (``RecordID``).

        Raises:
            ValueError: an invalid direction or edge name.
            TypeError: ``edge`` is not an edge model class or a string.
            SurrealDbError: an unsaved record; the edge model or ``model_class`` run on another connection
                than this record (v0.29.0: the traversal reads one database), before any request.

        Example::

            following = await user.get_related("follows", direction="out", model_class=User)
            followers = await user.get_related("follows", "in", User)  # positional
            everyone = await user.get_related(Follows, direction="both", model_class=User)
        """
        self._check_direction(direction)
        self._check_relation("get_related", self._edge_model(edge), model_class)
        edge_name = self._edge_name(edge)
        source = self._graph_source()

        # With a model class the caller wants whole records, so project them in the traversal
        # itself (``->edge->?.*``) instead of fetching ids and then selecting them: same
        # result, one round-trip instead of two (issue #156). Verified on 2.6.x and 3.x.
        projection = "?.*" if model_class is not None else "?"
        outgoing = f"->{edge_name}->{projection}"
        incoming = f"<-{edge_name}<-{projection}"
        # "both": the full ORM's two queries in one; `<->edge<->?` would return both ends of
        # every edge, so this record once per edge (measured on 2.7.0, 3.1.5 and 3.3.3).
        selected = {"out": outgoing, "in": incoming, "both": f"array::concat({outgoing}, {incoming})"}[direction]
        query = f"SELECT VALUE {selected} FROM ONLY $src;"

        client = await type(self)._connection_manager().get_client()
        results = await _client.query(client, query, _encoding.encode({"src": source}))

        if not isinstance(results, list) or len(results) == 0:
            return []

        # Results from SELECT VALUE ->edge->? are a flat list of record IDs/objects
        records = results

        if model_class is not None:
            # If results are RecordIDs, we need to SELECT them
            if records and isinstance(records[0], RecordID):
                # RecordIDs come from the database (typed/trusted) — bind them as a
                # query variable instead of string-interpolating, which both avoids
                # injection risk and the SurrealQL-escaped string form (e.g. "Table:⟨1⟩")
                # that validate_thing would reject.
                fetch_query = "SELECT * FROM $ids;"
                records = await _client.query(client, fetch_query, _encoding.encode({"ids": list(records)}))
                if not isinstance(records, list):
                    return []

            try:
                return model_class.from_db(records)  # type: ignore
            except (ValueError, TypeError):
                return records

        return records

    async def traverse(self, path: str) -> list[Any]:
        """
        Execute a graph traversal from this record.

        The path is validated and written into the statement; this record's id is bound, so a
        node whose id is not an identifier (``joe@x.com``) traverses like it saves.

        Args:
            path: A SurrealQL graph traversal path starting with ``->`` or ``<-``.

        Returns:
            A list of records found by the traversal.

        Raises:
            ValueError: an invalid path.
            SurrealDbError: an unsaved record.

        Example::

            # Friends of friends
            fof = await user.traverse("->follows->User->follows->User")
        """
        validate_graph_path(path)
        source = self._graph_source()

        query = f"SELECT VALUE {path} FROM ONLY $src;"
        client = await type(self)._connection_manager().get_client()
        results = await _client.query(client, query, _encoding.encode({"src": source}))

        if isinstance(results, list):
            return results
        return []

    @classmethod
    def objects(cls, tx: Transaction | None = None) -> Any:
        """
        Return a QuerySet for the model class.

        When ``tx`` is provided, the QuerySet's reads and bulk operations participate in
        that transaction (reads require an interactive transaction — WS + SurrealDB 3.x). A transaction of
        another connection than the model's (v0.29.0) raises ``SurrealDbError`` here, before anything is sent.
        """
        from .query_set import QuerySet

        if tx is not None:
            check_transaction(cls, tx, f"{cls.__name__}.objects(tx=)")
        qs = QuerySet(cls)
        if tx is not None:
            qs._tx = tx
        return qs

    @classmethod
    async def raw_query(
        cls,
        query: str,
        variables: dict[str, Any] | None = None,
    ) -> list[Self] | list[dict[str, Any]]:
        """
        Execute a raw SurrealQL query and return the rows of every statement.

        This method allows executing arbitrary SurrealQL queries directly against
        the database. It's useful for complex queries that can't be expressed
        using the QuerySet API.

        Every statement runs; the **list** results of every statement are concatenated in order, as the full
        SurrealDB-ORM does (v0.50.0; before, only the first statement's rows came back, with a warning). A statement
        whose result is not a list (``LET``, ``RETURN 5``, ``DEFINE``) contributes nothing, so ``RETURN 5`` alone
        returns ``[]``. A failing statement raises, even when it is not the first.

        Caveat with ``SELECT`` on several tables: the rows are hydrated together, as for one statement. Rows of
        another table become instances of this model when they validate (its fields optional), and when one row does
        not validate every row stays a ``dict``. Select this model's own table, or read dicts with ``get_client()``.

        Args:
            query: The SurrealQL query string to execute.
            variables: Optional dictionary of variables to substitute into the query.
                      Use $variable_name syntax in the query string.

        Returns:
            list[Self] | list[dict]: A list of model instances if every row matches
            the model schema, otherwise a list of dictionaries.

        Example:
            ```python
            # Simple query
            users = await User.raw_query("SELECT * FROM User WHERE age > 21")

            # With variables (safe from injection)
            users = await User.raw_query(
                "SELECT * FROM User WHERE status = $status AND age > $min_age",
                variables={"status": "active", "min_age": 18}
            )

            # Complex graph query
            results = await User.raw_query('''
                SELECT *, ->purchased->Product AS products
                FROM User
                WHERE id = $user_id
            ''', variables={"user_id": "user:123"})
            ```
        """
        # Sent verbatim: this is the caller's own SurrealQL, so the ORM does not rewrite it
        # (unquoting "$word" occurrences used to corrupt string literals — issue #156).
        client = await cls._connection_manager().get_client()
        results = statement_rows(await _client.query_all(client, query, _encoding.encode(variables or {})))
        try:
            return cls.from_db(results)  # type: ignore
        except (ValueError, TypeError, ValidationError):
            # If validation fails, return raw dicts
            return results

    # ==================== Stored Function Calls (v0.15.0) ====================

    @classmethod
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

        A convenience shortcut for code organised around models; it delegates verbatim to
        :meth:`SurrealDBConnectionManager.call_function`, which documents the arguments and
        the transaction semantics, on the model's connection (:meth:`get_connection_name`,
        v0.29.0). A stored function is **not** bound to a table, so calling it through one model
        rather than another of the same connection changes nothing::

            acquired = await GameTable.call_function("fn::acquire_lock", [table_id, pod_id])

        A ``tx`` of another connection than the model's raises ``SurrealDbError`` before anything.
        """
        check_transaction(cls, tx, f"{cls.__name__}.call_function()")
        return await cls._connection_manager().call_function(function, args, params=params, return_type=return_type, tx=tx)


def _library_class(cls: type) -> bool:
    """Whether *cls* is defined by ``surreal_orm_lite`` itself (``BaseSurrealEdge``), not by an application."""
    module = cls.__module__
    return module == "surreal_orm_lite" or module.startswith("surreal_orm_lite.")


def get_registered_models() -> list[type[BaseSurrealModel]]:
    """The model classes of the application (v0.38.0; the full SurrealDB-ORM's function) — a new list on each call.

    Built by a walk of ``BaseSurrealModel.__subclasses__()``, without a registry: depth first, each class's subclasses
    in the order ``__subclasses__()`` lists them (their definition order), a class reached twice (multiple inheritance)
    listed once. The walk descends into every subclass; a class is listed when it is not one of the library's own
    (``BaseSurrealEdge``) and its name does not start with ``_`` (an intermediate base such as ``_Timestamped``). An
    excluded class only leaves itself out: ``class Person(_Timestamped)`` and ``class Likes(BaseSurrealEdge)`` are
    listed. The order is the walk's — a class's subclasses right after it —, not the order in which the application
    defined its models. A class no longer referenced anywhere drops out once collected, so there is no registry to
    clear.

    ``migrations.introspect_models()`` and ``migrations.ModelIntrospector`` read it when no models are given; to keep
    some models out, pass them explicitly.

    Example:
        >>> [model.__name__ for model in get_registered_models()]
        ['Person', 'Employee', 'Likes']
    """
    result: list[type[BaseSurrealModel]] = []
    seen: set[type] = set()
    stack = list(reversed(BaseSurrealModel.__subclasses__()))
    while stack:
        cls = stack.pop()
        if cls in seen:
            continue
        seen.add(cls)
        if not _library_class(cls) and not cls.__name__.startswith("_"):
            result.append(cls)
        stack.extend(reversed(cls.__subclasses__()))
    return result
