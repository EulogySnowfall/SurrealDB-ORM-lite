# Connections

The connection manager, event loops and several databases.

## Context Manager

```python
async with SurrealDBConnectionManager():
    users = await User.objects().all()
# Connection automatically closed
```

`async with SurrealDBConnectionManager():` uses the current connection (the default, or the `using()` block's)
and closes that connection's client on exit.

## Connections and event loops

The manager caches **one client per event loop**. A SurrealDB WebSocket client is bound to
the loop it connected on, so reusing it from another loop is not merely wrong — it fails with
`got Future attached to a different loop`, or hangs. Keying the cache by loop means each one
gets its own connection:

```python
# Each asyncio.run() creates and closes its own loop. Both calls work.
asyncio.run(work())
asyncio.run(work())

# Two loops alive at once (threads, multi-loop servers) each keep their own client;
# neither evicts the other.
```

An entry whose loop has been closed is dropped the next time a client is requested. The stale
client is not closed — that would have to be awaited on a loop that is already gone — and its
socket is released when the loop is finalised.

- `close_connection()` closes **the running loop's** client of the current connection only (the default, or the
  one a `using()` block names).
- `close_all_connections()` tears down every cached client of every connection; `unset_connection()` does that for
  the default connection only, `remove_connection(name)` for a named one.
- `is_connected()` answers for the loop asking; called outside a loop, it reports whether any
  loop still holds a client.

Each named connection keeps its own per-loop clients in the same way
([section 30](#30-multiple-databases-add_connection-using)).

Long-lived single-loop applications are unaffected: one loop, one connection, as before.

An embedded URL is the exception: the engine runs in this process and is not bound to a loop, so
the manager keeps one client for the whole process ([section 26](embedded.md#26-embedded-engine-and-test-fixtures)).
While it is configured, `close_connection()` closes that client only, not the loop's server client:
`is_connected()` stays `True` on a loop that keeps one.

### The clients the ORM builds

Since v0.50.0 the clients are the official SDK 3.0's. Since v0.51.0 a client the ORM shares (the per-loop client of
`get_client()`) is built with the connection's resilience settings ([section 42](#42-connection-resilience-reconnect-token-renewal-status-and-events)):
the SDK reconnects a WebSocket with the connection's `ReconnectPolicy` (or not, with `reconnect=False`), and signs the
configured user in itself from the credentials the ORM gives the client, renewing it before its token expires
(`renew_access=True`). The ORM never signs that user in by hand, and no shared client holds a refresh token: a manager
`signin()` or `signup()` runs on a short-lived connection of its own, then the shared client takes the access token
only ([authentication](authentication.md#who-holds-the-refresh-token)). Short-lived clients (`ephemeral_client()`,
model-level sign-ins) are built as in v0.50.0: no reconnect, no renewal. Query streaming stays off. A WebSocket client
gets no request timeout (`timeout=None`: a long migration or index build is not cut; a dead peer is still detected by
the SDK's pings); an HTTP request keeps a 30-second deadline. The SDK's version check stays on: a server outside
SurrealDB 2.0.0 to 5.0.0 (excluded) raises `SurrealDbConnectionError` at connect time, naming its version.

`get_client()` returns that SDK 3.0 client, for what the ORM does not cover. Its methods are the SDK's: `query()`
returns one result per statement, `update(record).merge(…)` replaces `merge()`, and a plain `str` target is a table
name ([migration note](migrating-to-0.50.md#the-client-of-get_client)). A client the ORM gave up refuses every request
instead of reconnecting anonymously: after the SDK gave up reconnecting it (or, with `reconnect=False`, after its
WebSocket connection dropped), a kept client — an `InteractiveTransaction` begun before, a `LiveStream` — raises a
retryable `SurrealDbConnectionError` (retry the call; the ORM opens a new client); after `close_connection()`,
`reconnect()`, `invalidate()`, a new registration or `remove_connection()` it raises a non-retryable one (get a new
client with `get_client()`).

An HTTP answer is the server's answer: a status other than 408, 429, 502, 503 and 504 is not a lost connection, so
`reconnect()` over HTTP raises `SurrealDbAuthenticationError` for it; those five statuses are retryable connection
failures. Since v0.51.0 a 401 is made once more after a fresh sign-in or a renewal of the stored session, when the
connection renews access ([section 42](#token-renewal)).

## 30. Multiple databases (`add_connection()`, `using()`)

Since v0.29.0 one process can work with several databases at once. Beside the default connection
(`set_connection()`), `add_connection()` registers **named connections** — another database on the
same server, another server, or the embedded engine — and each model reads and writes through its
own. Each connection keeps its own clients, session, live streams, transactions and cached reads,
and decides on its own server line: a SurrealDB 2.x server and a 3.x server work side by side. The
examples of this section run on the embedded engine (`mem://`), with nothing to start.

```python
from surreal_orm_lite import BaseSurrealModel, SurrealConfigDict, SurrealDBConnectionManager

# Any URL works: ws://…/rpc or http://… (with user= and password=), mem://, surrealkv://<path>
SurrealDBConnectionManager.set_connection(url="mem://", namespace="shop", database="main")   # "default"
SurrealDBConnectionManager.add_connection("analytics", url="mem://", namespace="shop", database="analytics")

class Customer(BaseSurrealModel):                       # no connection key: "default"
    id: str | None = None
    name: str

class PageView(BaseSurrealModel):
    model_config = SurrealConfigDict(connection="analytics")
    id: str | None = None
    path: str

await Customer(id="ada", name="Ada").save()             # shop/main
await PageView(id="v1", path="/pricing").save()         # shop/analytics
names = SurrealDBConnectionManager.list_connections()   # ['default', 'analytics']
```

- `add_connection(name, *, url, user=None, password=None, namespace, database)` opens nothing:
  each connection opens its own clients on first use, as the default one does. Its arguments are
  checked before anything is registered — a non-empty name, URL, namespace and database, and a
  user and password for a server URL (optional on the embedded engine) — and a URL the installed
  SDK refuses raises `SurrealDbConnectionError`. `add_connection("default", …)` configures the
  default connection, as `set_connection()` does, with these checks.
- Registering a name again with the same settings changes nothing; with other settings, see
  [What each connection keeps for itself](#what-each-connection-keeps-for-itself).
- `get_config(name)` returns the settings as a frozen `ConnectionConfig` (`url`, `user`,
  `password`, `namespace`, `database`; the password is kept out of its `repr`), and `None` for a
  name that is not registered or for the default connection while it is not configured.
  `list_connections()` returns the registered names, `'default'` first while it is configured.
- `remove_connection(name)` unregisters a name and closes what it holds; a name that is not
  registered is a no-op, and `remove_connection("default")` is `unset_connection()`.
- `get_client(name)`, `close_connection(name)` and `transaction(name)` act on a named connection,
  and without a name on the current one
  ([Which connection a manager method uses](#which-connection-a-manager-method-uses)). For a name
  that is not registered, `get_client(name)` and `transaction(name)` raise `ValueError`, while
  `close_connection(name)` closes nothing.

### Routing a model

A model's `connection` key — `model_config = SurrealConfigDict(connection="analytics")`, the full
SurrealDB-ORM's key — sends every database call of the model to that connection: writes, reads
and every QuerySet, relations, `raw_query()`, `call_function()`, model auth, live queries, change
feeds and `as_of()`. A model without the key, or with `None`, uses the default connection.

```python
where = PageView.get_connection_name()                  # analytics
```

- `get_connection_name()` is the connection the model's calls use right now: the name of the
  `using()` block around the call, else the `connection` key, else `"default"`. It is resolved at
  every database call, so a QuerySet built outside a `using()` block and run inside it uses the
  block's connection; a live stream or a change feed resolves it once, when it starts.
- The key is checked when the class is defined (`TypeError` for a value that is not a string,
  `ValueError` for an empty one). Whether the name is registered is checked at the model's first
  database call (`ValueError`), so models can be declared before `add_connection()` runs.
- Subclasses inherit the key and may set their own; edge models (`BaseSurrealEdge`) and
  `AuthenticatedUserMixin` models take it too. `table_name` and `connection` are independent: two
  connections can each hold a table of the same name.

### Redirecting a block: `using()`

`using(name)`, the full SurrealDB-ORM's, runs a block of code against a named connection: inside
it every model, whatever its `connection` key, and every manager method that talks to a database
use that connection, with the exceptions of
[Which connection a manager method uses](#which-connection-a-manager-method-uses).

```python
async with SurrealDBConnectionManager.using("analytics"):
    elsewhere = await Customer.objects().count()        # 0
here = await Customer.objects().count()                 # 1
```

- The name is checked when the block is entered: one that is not registered raises `ValueError`
  before the block runs. `get_active_connection_name()` returns the block's name, `None` outside
  any block.
- Blocks nest, and the outer connection is back after the inner block, on an exception too.
- It is async-safe: the name lives in a `contextvars.ContextVar`, so concurrent tasks each see
  their own block. A task created inside the block keeps its connection for its whole life, even
  after the block exits; `asyncio.to_thread()` carries it, a new `threading.Thread` does not.
- Live streams and change feeds started inside the block keep its connection after it.
- `signin()` inside `using(name)` signs in that connection only.
- With the test helpers, `embedded_database()` inside `using(name)` isolates that connection, and
  `embedded_database(connection=name)` does so outside any block; inside a `using()` block, naming
  another connection raises `ValueError` (the block's models would reach their real database).

### Transactions and other operations across connections

SurrealDB runs a statement, and a transaction, in one database. So the ORM refuses, before sending
the statement, every operation that would mix two connections in one statement or one
transaction:

```python
from surreal_orm_lite import SurrealDbError

async with SurrealDBConnectionManager.transaction("analytics") as tx:
    await PageView(id="v2", path="/").save(tx=tx)

try:
    async with SurrealDBConnectionManager.transaction() as tx:      # the default connection
        await PageView(id="v3", path="/x").save(tx=tx)
except SurrealDbError as exc:
    refused = type(exc).__name__                        # SurrealDbError
```

- **A transaction is one connection's.** `transaction(name)`, or `transaction()` inside
  `using(name)`, opens it on that connection, with that connection's strategy (interactive on a
  3.x server over WebSocket, buffered otherwise). A model of another connection given that `tx=`
  raises `SurrealDbError`, before any request and any signal: its writes, `objects(tx=)`,
  `refresh(tx=)`, `call_function(tx=)`, and the manager's `call_function(tx=)`. Transactions of
  two connections are independent: nothing commits across connections.
- **Subqueries**: a `Subquery`, or a QuerySet used as a filter value, whose model runs on another
  connection than the statement around it raises `SurrealDbError`: SurrealDB would read it in the
  outer statement's database. Read it through its own connection first and filter on its values.
- **Relations**: `relate()`, `remove_relation()`, `remove_all_relations()` and `get_related()`
  raise `SurrealDbError` when the source, a target model instance, the edge model and
  `model_class` are not all on one connection. A `RecordID` or `"table:id"` target is not checked.
- **Links**: following a record link — `fetch()`, or a dotted path in `filter()`, `Q`, `select()`,
  `order_by()`, `values()` or an aggregation — through a field typed with a model of another
  connection raises `SurrealDbError`: SurrealDB resolves a link in the statement's database.
- **An on-disk embedded store** (`surrealkv://`, `file://`) is open under one name at a time in a
  process: a second name raises `SurrealDbConnectionError` until the first one closes it
  (`close_connection()`, `remove_connection()`). Two `mem://` names are two separate databases.
- Inside a `using()` block every model runs on the block's connection, so none of these refusals
  apply there.

What the ORM cannot see, and you keep on one connection yourself:

- a link followed through a field whose annotation names no model (`RecordID`, `str`, `dict`);
- graph arrows: `select("->likes->Post")`, `traverse()`;
- an edge saved with endpoint ids of another database;
- raw SurrealQL: `raw_query()`, `QuerySet.query()`, `call_function()`, `Transaction.add()`.

### What each connection keeps for itself

- **Its clients**: one per event loop, as the default connection's
  ([Connections and event loops](#connections-and-event-loops)); on the embedded engine, one for
  the whole process. `close_connection(name)` closes one connection's client on the running loop,
  `close_all_connections()` every connection's.
- **Its session**: `signin()`, `signup()`, `authenticate()`, `invalidate()`, `info()` and
  `clear_session()` act on the current connection, so sign in inside `using(name)`. A stored token
  is replayed on its own connection only, and an identity lost on one connection does not block
  another. An `AuthenticatedUserMixin` model signs in on its own connection.
- **Its live streams and change feeds**, bound to the connection when they start:
  `close_connection(name)` ends that connection's live streams only.
- **Its transactions**, with the strategy of its server: one process holds interactive
  transactions on a 3.x connection beside buffered ones on a 2.x connection.
- **Its stored-function signatures** (`call_function()`).
- **The ORM's cached reads** (`cache()`): a cached result is never served to another connection.
  An ORM write removes the cached reads of its table on every connection: more than needed, never
  a stale result.
- A WebSocket client the ORM gave up refuses every request instead of reconnecting anonymously: after its connection
  dropped the `SurrealDbConnectionError` is retryable (retry the call; the ORM opens a new client), after
  `close_connection()`, a new registration or `remove_connection()` it is not (get a new client with `get_client()`).
- Registering a name again with other settings, or removing it with `remove_connection()`, ends what the ORM holds
  on the old settings: a client still opening is closed unused (the embedded engine is closed only when its URL
  changed or the name was removed; otherwise it is kept and its session is selected again at the next call) and its
  caller gets a retryable `SurrealDbConnectionError` (retry the call), live streams end, a change feed ends at its
  next read (`SurrealDbConnectionError`: its cursor belongs to the old database, start a new one), and an open
  `transaction()` is cancelled when its block ends, with nothing committed (`SurrealDbConnectionError`: open it
  again). After `remove_connection()`, a call already under way on the name opens no new client on the old settings:
  one still waiting for the embedded engine while another thread held it raises `ValueError`
  (`Connection not been set ('<name>').`). A client you obtained yourself with `get_client()` before the change is
  yours: on WebSocket its socket is closed and its next request fails; an HTTP client keeps the namespace and database
  it was opened on, so call `get_client()` again; an embedded client is the connection's one in-process session: it
  follows a new namespace or database at the ORM's next call, but after a new URL or `remove_connection()` it is the
  previous engine (with SDK 2.x still running), so stop using it, as after `close_connection()`.
  `set_connection()` and the `set_*()` setters do none of this: clients opened on the previous
  settings keep serving, as in earlier versions.

Entries you cache yourself with `QueryCache.make_key()` and `set()` are not scoped to a connection: the key is
built from the table, the statement and the variables only. When the same statement runs on two connections, put
the connection's name among the variables (keep the table name as it is, so the ORM's writes still invalidate the
entry).

```python
from surreal_orm_lite import QueryCache

statement = "SELECT count() AS n FROM page_view GROUP ALL;"
key_main = QueryCache.make_key(statement, {"connection": "default"}, "page_view")
key_analytics = QueryCache.make_key(statement, {"connection": "analytics"}, "page_view")
distinct = key_main != key_analytics                   # True
```

### Which connection a manager method uses

A manager method acts on the **current connection** — the `name` it is given, else the innermost
`using()` block's, else the default one — except where this table says otherwise:

| Method                                                                                                                                                                                                                                                                                      | Acts on                                                                                         |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| `add_connection()`, `remove_connection()`, `get_config()`, `list_connections()`, `using()`, `get_active_connection_name()`                                                                                                                                                                  | the registry, by the name given                                                                 |
| `set_connection()`, `unset_connection()`                                                                                                                                                                                                                                                    | always the default connection                                                                   |
| `close_all_connections()`                                                                                                                                                                                                                                                                   | every connection, on every event loop                                                           |
| `get_client(name)`, `close_connection(name)`, `transaction(name)`                                                                                                                                                                                                                           | _name_, else the current connection                                                             |
| `subscribe_live(uuid)`, `kill(uuid)`                                                                                                                                                                                                                                                        | the connection whose live stream started _uuid_ on this event loop, else the current connection |
| every other method: the session methods (`signin()`, `info()` …), the getters and setters (`get_url()`, `set_database()` …), `reconnect()`, `validate_connection()`, `ephemeral_client()`, `call_function()`, `is_connected()`, `is_embedded()`, `async with SurrealDBConnectionManager():` | the current connection                                                                          |

A coroutine method (`get_client()`, `signin()`, `close_connection()` …) resolves the connection
when it is awaited, and a context manager (`transaction()`, `ephemeral_client()`) when it is opened
by `async with` (strictly, when it is called), so both act on the connection of the `using()`
block they are written in.

A manager method you replace by hand, in a test for instance, is inherited by every connection, so
it intercepts the calls of every connection. Save what the class body holds,
`vars(SurrealDBConnectionManager)[name]`, and put that back: pytest's `monkeypatch.setattr()` and
`unittest.mock.patch.object()` already do. Saving `SurrealDBConnectionManager.<name>` instead, which
worked while there was one connection, saves a method bound to `SurrealDBConnectionManager`: put
back, it is what every connection inherits, and it acts on the current connection, so a model with
a `connection` key reads and writes the current connection's database, with no error.

```python
async def offline():
    raise ConnectionError("no database in this test")

saved = vars(SurrealDBConnectionManager)["get_client"]
SurrealDBConnectionManager.get_client = offline         # every connection calls offline()
try:
    await PageView.objects().count()                    # raises ConnectionError
except ConnectionError:
    pass
finally:
    SurrealDBConnectionManager.get_client = saved       # the classmethod again
views = await PageView.objects().count()                # 2
```

### Coming from the full SurrealDB-ORM

- Same names: `add_connection()`, `remove_connection()`, `get_config()`, `list_connections()`,
  `get_active_connection_name()`, `using()`, `ConnectionConfig`, `SurrealConfigDict(connection=)`,
  `get_connection_name()`, `get_client(name)`, `close_connection(name)`.
- `ConnectionConfig` has the same fields in the same order, built by position or by keyword, without `protocol`
  (the official SDK speaks CBOR only); `user` and `password` may be `None` (the embedded engine needs neither).
- `close_connection()` without a name: closing an embedded `mem://` client discards its database, so
  `close_connection()` without a name stays on the current connection; `close_all_connections()` closes every one
  (full ORM: `close_connection()` closes every connection).
- `list_connections()` lists `'default'` first while it is configured (full ORM: registration order).
- Registering a name again with other settings closes its open clients and ends what the ORM holds on the old
  settings (full ORM: drops the clients without closing them). `set_connection()` keeps its open clients, as in
  earlier lite versions.
- The getters, the setters and `reconnect()` follow `using()` (full ORM: the default connection).
- `transaction(name)`, `embedded_database(connection=)` and the errors for operations across connections are lite
  additions.
- `add_connection()` checks its arguments before registering anything (a non-empty name, URL, namespace and
  database; a user and password for a server URL, optional on the embedded engine), and a model's `connection` key
  must be a non-empty string, checked when the class is defined (full ORM: no checks). `ConnectionConfig` keeps the
  password out of its `repr`.
- `get_client(name)`, `close_connection(name)` and `transaction(name)` accept `name` in code, but
  `inspect.signature()` does not show it, so FastAPI's `Depends(SurrealDBConnectionManager.get_client)` adds no
  `?name=` query parameter: a request never chooses the connection (full ORM: `name` is visible and becomes a query
  parameter).

## 42. Connection resilience (reconnect, token renewal, status and events)

Since v0.51.0 a connection rides out a dropped WebSocket and keeps its tokens valid on its own. With the defaults
nothing is needed:

```python
from surreal_orm_lite import ReconnectPolicy, SurrealDBConnectionManager

SurrealDBConnectionManager.set_connection(
    "ws://localhost:8000/rpc", "root", "root", "ns", "db",
    reconnect=True,        # the default: the SDK's reconnect policy (ReconnectPolicy())
    renew_access=True,     # the default: tokens renewed before they expire, or when the server refuses them
)
```

`add_connection()` takes the same two keyword arguments, and `get_config()` returns them on its `ConnectionConfig`
(`reconnect`, `renew_access`, appended after the five v0.29.0 fields).

### What a drop does

When the socket of a WebSocket connection drops, the SDK reconnects it with the connection's policy:

- **Requests made during the outage wait**, then run once the connection is back: no error at all. `get_client()`
  keeps returning the **same** client, and a client you kept keeps working.
- **A request in flight at the drop** raises `SurrealDbConnectionError` with `retryable=True` and **`may_have_run=True`**:
  the server may have run it before the socket went. A `commit()` in flight is `retryable=True` and `may_have_run=True`
  too. The ORM never sends such a request again; a retry loop decides, and reads `may_have_run` before running a write
  again.
- **When the SDK gives up** (the policy's attempts used), the requests that waited raise a retryable
  `SurrealDbConnectionError` with `may_have_run=False` (nothing was sent), and the next call opens a new client.
- **An interactive transaction** (SurrealDB 3.x and 4.x) does not survive a drop: the server rolled it back. Its next
  statement, or its commit, raises a retryable `SurrealDbConnectionError` with `may_have_run=False` before anything is
  sent, and leaving the block sends nothing more. On 2.x a transaction is buffered and sent at commit, so it simply
  commits after the reconnect.
- **Live streams** resubscribe on the same client once it is back ([realtime](realtime.md#surviving-a-dropped-connection)).

```python
import asyncio

from surreal_orm_lite import SurrealDbConnectionError

async def save_with_retry(order, attempts=3):
    for attempt in range(attempts):
        try:
            return await order.save()
        except SurrealDbConnectionError as error:
            if not error.retryable or error.may_have_run or attempt == attempts - 1:
                raise                          # may have run: check before writing again
            await asyncio.sleep(0.5 * 2**attempt)
```

`ReconnectPolicy` names the SDK's options:

| Field        | Default | Meaning                                               |
| ------------ | ------- | ----------------------------------------------------- |
| `attempts`   | `5`     | reconnect attempts before giving up; `None`: no limit |
| `delay`      | `1.0`   | seconds before the first attempt                      |
| `max_delay`  | `60.0`  | the longest wait between two attempts                 |
| `multiplier` | `2.0`   | how the wait grows from one attempt to the next       |
| `jitter`     | `0.1`   | a random share (0 to 1) added to each wait            |

A bad value raises `TypeError` or `ValueError` when the policy is built. With `ReconnectPolicy(attempts=None)` the
requests made during an outage wait until the server is back: bound them with `asyncio.timeout()` where that matters.
The policy applies to WebSocket URLs only: HTTP has no socket to reconnect, and the embedded engine never drops.

### Identity across a reconnect

**A request never runs under another identity than the one the ORM put on the client.** After a reconnect, the ORM
confirms that identity with the server before any request runs (one round trip per reconnect, not per request):

- the stored session (`signin(..., store=True)`, `authenticate()`) comes back on the same client. If the server refuses
  its access token, the ORM renews it with the stored refresh token (below); when it cannot, the session is
  forgotten and the requests that waited raise `SurrealDbAuthenticationError` (the v0.21.0 rule for a refused session);
  the next call runs as the configured user on a new client;
- a `store=False` identity comes back on the same client while its token is valid. When it cannot, the loop enters the
  lost-identity state of v0.28.0: every call raises `SurrealDbAuthenticationError` until you sign in again, call
  `invalidate()` or `reconnect()`;
- a client whose identity or settings are no longer the connection's (another `signin(store=True)`,
  `clear_session()` or `invalidate()`, on any event loop; a setter used without `reconnect=True`) is replaced: the
  requests that waited raise a retryable `SurrealDbConnectionError`, and the next call runs on a new client with the
  connection's current identity and settings.

#### Raw identity calls on a `get_client()` client

Identity changes made directly on the SDK client — `client.signin()`, `client.authenticate()`, the `token` setter —
are not seen by the ORM ([realtime](realtime.md#surviving-a-dropped-connection)). Since v0.51.0 they also **do not
survive a reconnect**: the ORM puts back what it put on the client. A stored session is put back on the same client; a
`store=False` identity is lost (the lost-identity state above); a client at the configured identity is replaced, and
the requests that waited raise a retryable `SurrealDbConnectionError`. To change the connection's identity, use the
manager's `signin()`, `signup()` and `authenticate()`.

### Token renewal

With `renew_access=True` (the default):

- **The configured user** (`set_connection()`'s user) is signed in and renewed by the SDK before its token expires, on
  WebSocket and HTTP, including after `invalidate()`. An HTTP connection no longer fails once the server's token
  duration has passed.
- **The stored session** (SurrealDB 3.x and 4.x, an access method `WITH REFRESH`): when the server refuses its access
  token — after a reconnect, or over HTTP — the ORM spends the stored refresh token once, stores the new pair,
  announces it to the `"auth"` listeners and runs the request under the same user. Persist the pair from the
  `"auth"` event if you keep it outside the process: refresh tokens rotate.
- **An HTTP request refused with 401** is made once more: on a new client signed in afresh for the configured user
  (every request refused on the old client shares that one new client; the old one is closed once idle), or once the
  stored session is renewed. A 401 means the server ran nothing, so the request never runs twice. A second 401, or a
  stored session with no refresh token left, raises `SurrealDbConnectionError` (`retryable=False`, `may_have_run=False`)
  as in v0.50.x, and the session is kept.

With `renew_access=False` none of that happens, as in v0.50.x: the SDK never renews the configured user (an HTTP
connection fails after the token duration), the ORM never spends the stored refresh token on its own, and a 401 is
raised. A reconnect still signs the configured user in afresh: that is a reconnect, not a renewal.

The ORM is the only owner of the stored refresh token: no shared client holds it, and a manager `signin()` or
`signup()` exchanges the credentials on a short-lived connection of its own ([authentication](authentication.md#who-holds-the-refresh-token)).

### Renewing and revoking by hand

```python
tokens = await SurrealDBConnectionManager.refresh_tokens()   # the stored pair, renewed now
await SurrealDBConnectionManager.revoke_tokens()             # no renewal from now on; the session stays
```

`refresh_tokens()` renews the stored session with its refresh token, stores the new pair, returns it and announces it
(`"auth"`); this loop's client takes the new access token. Concurrent calls, on any event loops, spend the token once
and all get the same pair. `revoke_tokens()` waits for a renewal in progress, revokes the refresh token on the server
and forgets it (`"auth"` with `refresh=None`); the access token keeps working until it expires. Both raise
`SurrealDbAuthenticationError` before sending anything when no refresh token is stored, on SurrealDB 2.x and on an
embedded URL ([authentication](authentication.md#refresh-tokens-and-several-event-loops)).

### Status and events

```python
SurrealDBConnectionManager.get_status()   # "connected", "connecting", "reconnecting" or "disconnected"

def announce(*args):
    print("connection event", args)

stop = SurrealDBConnectionManager.on("reconnecting", announce)
SurrealDBConnectionManager.on("auth", lambda tokens: persist(tokens))   # AuthTokens | None
stop()                                                                    # unregister (idempotent)
```

`get_status()` answers for this event loop's client of the current connection and never opens one:
`"disconnected"` without a client, the WebSocket client's status, `"connected"` for an HTTP client or an open embedded
engine. `on(event, callback)` registers on the current connection (the `using()` block's, else the default) for every
client it shares, on every event loop, now and later; it returns a function that unregisters it.

| Event            | Arguments               | When                                                                 |
| ---------------- | ----------------------- | -------------------------------------------------------------------- |
| `"connecting"`   | none                    | a WebSocket connection opens                                         |
| `"connected"`    | the server version      | opened or reconnected (may come more than once per connection)       |
| `"reconnecting"` | none                    | the socket dropped and the SDK reconnects                            |
| `"disconnected"` | none                    | closed by the server or the network, or the SDK gave up              |
| `"error"`        | a `SurrealORMError`     | a failed reconnect attempt or renewal; the SDK's error as its cause  |
| `"auth"`         | `AuthTokens`, or `None` | the stored session changed (sign-in, renewal, revocation, forgotten) |

A callback runs where the change was noticed; an `async def` callback is scheduled as a task on that event loop; an
exception it raises is logged and ignored. Only the connection's shared clients emit: never a short-lived connection
(`ephemeral_client()`, a model-level sign-in, the manager's sign-in exchange), never a client the ORM closed or gave
up (`close_connection()`, `reconnect()` and `invalidate()` close the previous client without a `"disconnected"`).
`"auth"` is the ORM's own event, for the stored session only: never for the configured user. On an embedded URL `on()`
registers but nothing fires.

### `reconnect()` without a gap

`reconnect()` opens a new client (signed in, the stored session put on it), publishes it at once, then closes the
previous one once the ORM requests in progress on it and the interactive transactions other tasks opened on it have
ended, or after `SurrealDBConnectionManager._reconnect_drain_timeout` seconds (30): what still runs then is cut
(`may_have_run=True`). It returns after that close. If the new client cannot be opened, it raises
`SurrealDbConnectionError` and the previous client stays in use. Live streams end and a lost-identity state ends, as
before. Requests made directly on a `get_client()` client are not waited for. A transaction of the calling task is not
waited for either: to bound the call from inside one, use `async with asyncio.timeout(...)`, since on Python 3.11
`asyncio.wait_for()` runs it in a task of its own, which then waits for the transaction. `validate_connection()` and the
setters' `reconnect=True` close the previous client at once, as in v0.50.x.

### `reconnect=False`

The v0.50.x behaviour: the SDK does not reconnect, and a dropped client is replaced by the ORM at the next call (the
stored session replayed, live streams resubscribed on the new client, a `store=False` identity lost). A request caught
by a WebSocket drop is refused before anything is sent, with a retryable error. `renew_access` is independent of it.

### Limitations

- **SurrealDB 2.x and raw `let()`**: a `get_client()` client on which the application set variables with the SDK's
  `let()` cannot reconnect on 2.x (the server refuses them before the session is signed in again); the SDK gives up
  and the next call opens a new client. The ORM never calls `let()`; pass variables to `query()` instead.
- **Stored-session renewal** needs refresh tokens (SurrealDB 3.x and 4.x). On 2.x a stored session the server refuses
  is forgotten, as in v0.50.x.
- **Events and status** are WebSocket ones; an HTTP client reports `"connected"` and emits only `"auth"`.

### Live queries while the default connection is HTTP

Live queries need a WebSocket. Keep HTTP for the default connection and give the models you stream a WebSocket
connection of their own:

```python
SurrealDBConnectionManager.set_connection("http://localhost:8000", "root", "root", "ns", "db")
SurrealDBConnectionManager.add_connection(
    "live", url="ws://localhost:8000/rpc", user="root", password="root", namespace="ns", database="db",
)

class Order(BaseSurrealModel):
    model_config = SurrealConfigDict(connection="live")   # or: async with SurrealDBConnectionManager.using("live")
    ...

async with Order.objects().live() as stream:   # rides out a drop of the "live" connection
    async for event in stream:
        ...
```

### Coming from the full SurrealDB-ORM

- Same: reconnecting by default, an HTTP request refused with 401 made once more after a fresh sign-in,
  `refresh_access_token()`, `AuthResult` unpacking as `(user, token)`, `_reconnect_drain_timeout` (30 s), `reconnect()`
  returning after the previous client closed.
- Lite only (the official SDK's own reconnect and renewal): `ReconnectPolicy` with `reconnect=` and `renew_access=`,
  `on()`, `get_status()`, `refresh_tokens()`, `revoke_tokens()`, `SurrealDbConnectionError.may_have_run`,
  `SurrealDbAuthenticationError.tokens`.
- `reconnect()` ends the live streams of the connection (v0.21.0); the full ORM keeps them.
- Raw identity calls on a `get_client()` client do not survive a reconnect (see above); the full ORM's own SDK replays
  whatever token it holds.
- `refresh_access_token()` raises `SurrealDbAuthenticationError` (a `SurrealDbError` subclass), as `refresh()` does;
  the full ORM raises `SurrealDbError("Token refresh failed")` or `DoesNotExist`.
