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
`rift_state` on first start. The account needs to read and insert, update
and delete rows in that table. MariaDB uses InnoDB.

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
* By default [permissions](permissions.md) use the instance database.
  Set `database.permissions = false` to use `permissions.file` or
  `cluster.permissions` instead.
* The [player directory](#player-directory) retains account names, addresses
  and language preferences. Set `database.players = false` to disable new
  tracking and directory queries. This setting leaves existing rows intact.
* Select `storage = { database = true }` to include the [Lua key-value
  store](lua.md) and its configured quota.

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
Each login, switch, departure or
language edit updates only the affected account. Startup and database copies
read up to 4,096 player records per query and verify each page against the
next expected slot. Each of the three other snapshots fits in 20 MiB.
Size server packet limits for your largest encoded snapshot, including
base64 overhead for Lua values. Treat the table and exports as sensitive.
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

Rift checks the session once a second. If a database operation fails or
the worker dies, the controller shuts down and returns a failure status.
Restart it to establish a new session and reload durable state. Clean
shutdown releases the lock after managed workers finish. After a network
failure, takeover also depends on when the database server detects the
lost connection. Configure server keepalives and route traffic only to a
ready controller. A database lock protects Rift writes. Arrange separate
fencing for shared game files and any external systems.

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
and preserves IDs and revisions. A failed transfer rolls back that
transaction. The command can create an empty destination file or table.

To move between PostgreSQL and MariaDB, export with the old configuration
and import with the new one. Use the same registration definitions and
enable the same optional stores on both sides. The command copies the Gyr
instance database format. Legacy database schemas and separate JSON files
require their own migration. Test recovery from an export before retiring
the original database.
