# Instance databases

Use an instance database to keep service registrations, permission edits and
player history across restarts. SQLite works on a single host. PostgreSQL and
MariaDB let a second host take over the same instance.

Install the matching `rift-database` executable beside `rift`. The two
programs are written in Gyr. A source build with `make proxy database`
builds both. Rift starts the database worker only when a configuration
selects a database. Without this setting, the proxy can run on its own.

## SQLite

With the worker installed, `rift init` enables SQLite in the generated
configuration. If the worker is absent during initialization, the new file
contains a commented example. Installing or removing a worker later never
changes the configuration. A configured database requires its worker at
every startup.

To select a different database path, set the following field in `rift.lua`.

```lua
database = { backend = "sqlite", file = "state/rift.sqlite3" },
```

The default file is `rift.sqlite3` beside the configuration. Paths in the
configuration are relative to its directory. On first start, Rift creates
missing directories and a private database file. Keep its directory writable
only by the controller account. The adjacent `.lock` file coordinates
ownership and must stay in place while Rift is running. Use a local
filesystem that supports file locking.

## PostgreSQL and MariaDB

Prepare a dedicated database and account. For PostgreSQL the default schema
is `public`. If you choose a different schema, create it first and grant the
account usage and table creation there. For MariaDB, grant access to the
database in the connection URL or the one selected by `schema`. Rift creates
`rift_state` and `rift_session` on first start. The account needs to read,
insert, update and delete state rows, and read, insert and update the
single session row. Grant table creation rights when upgrading an existing
installation. Both MariaDB tables must use InnoDB.

Pass the URL through a secret environment variable in your service manager.
Use percent encoding for reserved characters in credentials. Example URL
shapes are shown below.

```text
postgres://rift:PASSWORD@db.internal:5432/rift
mariadb://rift:PASSWORD@db.internal:3306/rift
```

The schemes `postgresql` and `mysql` also work for their respective
drivers. Choose the corresponding backend in the returned table.

```lua
database = {
    backend = "postgres",          -- or "mariadb"
    url_env = "RIFT_DATABASE_URL",
    timeout_ms = 5000,
    ca = "certs/database-ca.pem",  -- omit for system trust roots
},
```

The worker verifies the TLS certificate chain and server name. A configured
PEM bundle supplies the trust roots for this connection. The default ports
are 5432 and 3306. PostgreSQL accepts `?sslmode=verify-full` or
`?sslmode=require` with the same verification. MariaDB accepts
`?require_ssl=true`. For isolated local test servers, the explicit options
`?sslmode=disable` and `?require_ssl=false` disable TLS. They conflict with
`ca`. Rift rejects unrecognized URL options.

For PostgreSQL failover, list up to 64 endpoints in the authority. Each
attempt uses the corresponding hostname for certificate verification.
Set `target_session_attrs=read-write` to skip read-only sessions before
taking the instance lock. The default `any` accepts either session type.

```text
postgresql://rift:PASSWORD@db1.internal:5432,db2.internal:5432/rift?target_session_attrs=read-write
postgresql://rift:PASSWORD@/rift?host=db1.internal,db2.internal&port=5432,5433&target_session_attrs=read-write
```

All endpoints must belong to the same database installation. On reconnect
Rift rechecks the owner and the last confirmed write before resuming.
The driver never replays an unverified commit on a different database.

On Unix, specify the PostgreSQL socket directory or the full MariaDB
socket path. A percent-encoded directory also works in a PostgreSQL host
position. Use an account with the appropriate local authentication policy.
Omit the password for a passwordless PostgreSQL peer login.

```text
postgresql://rift@/rift?host=%2Fvar%2Frun%2Fpostgresql&port=5432
mariadb://rift:PASSWORD@localhost/rift?socket=%2Fvar%2Frun%2Fmysqld%2Fmysqld.sock
```

Local sockets use filesystem access controls and database authentication.
A local path combined with a CA file or a requirement for TLS is rejected.

| Setting | Default | Meaning |
| --- | --- | --- |
| `backend` | Required | `sqlite`, `postgres` or `mariadb` |
| `file` | `rift.sqlite3` | SQLite database path |
| `url_env` | `RIFT_DATABASE_URL` | Server connection URL, read once at startup |
| `schema` | `public` on PostgreSQL, URL database on MariaDB | PostgreSQL schema or MariaDB database |
| `timeout_ms` | 5000 | Timeout for each server connect, authentication or SQL operation, from 100 to 30000 ms |
| `ca` | System trust roots | PEM bundle for the database connection |
| `permissions` | `true` | Persist permission changes and their audit records |
| `players` | `true` | Retain a directory of recently seen players |
| `standby` | `false` | Wait for the instance owner to exit |

The URL variable and schema names use up to 63 ASCII letters, digits and
underscores, with a letter or underscore first. `file` is specific to
SQLite. The URL, schema, CA and timeout settings apply to server databases.
Changing database settings requires a restart.

Run `rift check rift.lua` with the same environment as the service. This
checks connectivity and validates existing records against the configuration
without claiming ownership or creating a missing table or file. A successful
check of an empty database still requires creation rights at first start.
An unreadable or incompatible record prevents startup.

## What persists

* The [managed server](managed-servers.md) registration snapshot stores
  group members, instance identifiers, group modes, disabled members,
  node schedules and pending removals.
  Omit `managed_state` when using a database.
* By default [permissions](permissions.md) use the instance database,
  including the permission audit archive and last-seen name bindings.
  Set `database.permissions = false` to use `permissions.file` or
  `cluster.permissions` instead.
* The [player directory](#player-directory) retains account names, addresses
  and language preferences. Set `database.players = false` to disable new
  tracking and directory queries. This setting leaves existing rows intact.
* Each standalone [persistent plugin](plugins.md) keeps its private store
  in the instance database. An existing `.rift-NAME.store` file is imported
  on the first successful activation if the plugin has no database record.
* Select `storage = { database = true }` to include the [main Lua store](lua.md).
  The [per-owner quotas](host-services.md#persistent-state) stay in the
  configuration. In a persistent cluster, use a cluster backup to retain
  private plugin stores.

Configuration, game directories, world backups, templates, software caches,
cluster logs and separately configured files stay outside this database.
A standby needs access to its own copies or the same underlying storage.
Use a separate database or schema for each active proxy. In a Raft cluster,
the database is local to one member and cluster replication remains
responsible for shared cluster data.

Rift stores versioned rows in `rift_state(slot, format, payload)`. Slots
1 through 3 hold the managed, permission and Lua snapshots in format 1.
Slots 4 through 4,194,307 hold checksummed player records in format 2,
with 32-bit slot indices. Older player records are incompatible. Deploy
the proxy and database worker together and start with a new database.
Permission audit pages use format 3 starting at slot 4,194,308. The
permission snapshot records how many archive bytes are committed. A
partially written suffix stays invisible after an interrupted edit.
Database copies preserve the archive with its snapshot.

Format 4 uses negative slots for private plugin headers and overflow pages
of both kinds of store. Up to 128 plugin names retain separate records.
Snapshots over 1 MiB use 1 MiB pages. Rift writes an inactive set of pages
first, then switches the owner header in one commit. A failed write can leave
unused pages. Database copies preserve both generations. Size storage for
both generations and base64 encoding overhead.

Each login, switch, departure or language edit updates only the affected
directory account. Startup and database copies
read up to 4,096 player records per query and verify each page against the
next expected slot. Each individual SQL payload fits in 20 MiB.
Size server packet limits for your largest encoded row. Treat the table and exports as sensitive.
Use the operator interfaces to change records.

## Player directory

The directory keeps the 4,194,304 most recently seen accounts. Record
storage grows in pages of 1,024 accounts as players join. A standalone
proxy evicts the oldest offline record when full. It keeps records in
memory until restart if no database is configured. A [persistent
cluster](shared-data.md) uses one directory in Raft, including when peers
have no SQL database. All peers evict the same least recently seen record
in committed order. A name match ignores case and selects the most recent
account with that name. UUIDs are stable across renames for authenticated
players. Use UUIDs for administrative changes.

```sh
rift admin directory
rift admin directory Alex
rift admin directory search Al 10
rift admin language Alex de_DE
rift admin language Alex default
```

Directory reads require the `audit` grant. The newest entries appear first.
The default result limit is 20 and the maximum is 100. Records include
`uuid`, `name`, `first_seen`, `last_seen` in Unix seconds, `last_ip`,
`last_server`, `online` and an optional `language`. The IP address may come
from a trusted forwarding proxy. Restrict access to operators and plugins
that need this information. Set `players = { record_ip = false }` at the
top level to leave `last_ip` empty on future observations while preserving
names, language and recent activity. Changing this setting does not purge
existing records, earlier log entries or backups.

Changing the preferred language requires the `console` grant. A tag has at
most 32 ASCII letters, digits, underscores or hyphens. The change applies to
the current session and future joins. Use `default` to resume the client's
reported locale. [Lua](lua.md) exposes the same directory through
`rift.players.lookup`, `rift.players.search` and `rift.players.set_language`.

## Standby controllers

Start the primary with ordinary settings. Start a standalone spare with
the same database, registrations, configuration and secrets, and set
`standby = true`. The spare waits before opening game or operator listeners
or launching servers. It retries ownership every second and loads current
state after obtaining the lock. A second ordinary controller exits with an
error. Standby mode and a Raft cluster cannot be combined.

The server lock belongs to the same persistent SQL session that executes
mutations. Use a direct connection or session-affine pooling. PostgreSQL
uses a database and schema scoped advisory lock. MariaDB uses a named lock
for the selected database. For SQLite, controllers on the same host use the
adjacent lock file.

Rift checks the session once a second. If a PostgreSQL or MariaDB connection
drops, Rift reconnects with the original credentials and TLS settings. During
an outage it pauses new game connections, rejects database changes and
continues checking for recovery. The operator status reports
`"admission":"database"`. A waiting standby also reconnects if its session
drops. In a persistent cluster, the SQL mirrors of the directory, Lua store
and committed server placements catch up from Raft state after recovery.
Clean shutdown releases the lock after managed workers finish.

The original controller resumes only after taking the lock again and
matching the token stored in `rift_session`. Every new owner replaces that
token. If the previous session still holds the lock, Rift waits for the
server to release it. If another controller took over, even briefly, the old
controller exits with a failure status. Upgrade all controllers together.
Use a single writable primary with durable commits. Route traffic only to
a ready controller and configure server keepalives so stale sessions release
their locks promptly. Protect shared game files and external systems
separately.

Each live SQL write changes the token in the same transaction as the data.
If the reply to `COMMIT` is lost, Rift reads the token under the lock to
determine whether the write committed. It retries only after confirming
that the transaction did not commit. An unresolved commit, a lost lock,
an incompatible database, a failed SQL statement or a dead worker still
stops the controller. Check durable state before resubmitting an uncertain
change. SQLite failures retain the same stop-on-error behavior.

## Copy between backends

Stop controllers and standby processes first. Use a SQLite file as the
portable copy. File arguments on the command line resolve from the shell's
working directory. The configuration defaults to `rift.lua`.

```sh
rift database copy --to ./snapshot.sqlite3 production.lua
rift database copy --from ./snapshot.sqlite3 replacement.lua
rift database copy --from ./snapshot.sqlite3 --replace replacement.lua
```

Both sides require exclusive ownership. Rift validates the source against
the configuration before opening the destination. An empty source is
refused. The destination must be empty unless you supply `--replace`.
Replacement deletes and rewrites the destination rows in one transaction
and preserves IDs and revisions. Session tokens stay local to each server.
A connection loss aborts the copy without replaying it. If the connection
drops during `COMMIT`, verify the destination before retrying. The command
can create an empty destination file or table.

To move between PostgreSQL and MariaDB, export with the old configuration
and import with the new one. Use the same registration definitions and
enable the same optional stores on both sides. The command copies the Gyr
instance database format. Legacy database schemas and separate JSON files
require their own migration. Test recovery from an export before retiring
the original database.
