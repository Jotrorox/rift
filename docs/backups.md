# Backups and restores

Rift backs up a stopped, persistent [managed server](managed-servers.md) to a local repository. Each snapshot contains a complete copy of its directory, including world data, configuration, plugins and the ownership marker. Restoring replaces the whole directory and leaves the server stopped.

## Configure a repository

Add this table to the root of your Lua configuration. The [named server example](../examples/managed.lua) includes the same settings as comments.

```lua
backups = {
    directory = "backups",
    keep = 7,
    interval_ms = 0,
    max_bytes = 64 * 1024 * 1024 * 1024,
    max_files = 100000,
},
```

| Field | Default | Meaning |
| --- | --- | --- |
| `directory` | `"backups"` | Local repository, relative to the Lua file or absolute |
| `keep` | `7` | Retain the newest 1 to 64 valid snapshots per instance |
| `interval_ms` | `0` | Zero for manual operation. Set 60000 to 2592000000 for a schedule between one minute and 30 days. |
| `max_bytes` | 64 GiB | Maximum combined file contents in one snapshot, from 1 byte to 1 TiB |
| `max_files` | 100000 | Maximum combined files and directories, from 1 to 1000000 |

Choose a dedicated repository outside the server directories. Keep the Lua configuration, registration state, other servers and template sources outside directories you plan to restore. The resolver rejects overlapping destinations. The repository needs space for a new snapshot before retention removes any previous ones. A restore also needs enough free space beside the server for another copy of the complete world.

Validate with `rift check`, then restart Rift to activate backup settings. Only one Rift process may hold the repository lock. Protect this directory with filesystem permissions. Snapshots can include credentials, logs and private world data. Copy completed archives to separate storage for disaster recovery.

## Prepare a server

A server must be registered with `storage = "persistent"`, the default. A template creates its ownership marker during provisioning. For a manually prepared directory, start the server once with backups enabled. Rift writes `.rift-instance` after the server reaches readiness. If an unrelated marker already exists, Rift leaves it in place and refuses to back up or restore that directory.

A backup or restore requires an idle, stopped instance with no pending starts, retries, connections or players and an unused backend port. The supervisor checks ownership again before publishing a backup or installing a restore. It prevents starts and joins to that instance until the operation finishes. Each proxy processes one backup or restore at a time.

For a [kept world](managed-servers.md#keep-a-world-online-during-a-proxy-restart), explicitly stop the game first. A proxy restart can leave the game running. Rift checks that the keeper has released its ownership lock and excludes its private sibling directory from the world snapshot.

## Back up and inspect

The operator account needs the `backups` permission. Stopping or starting a server also requires `servers`.

```sh
./rift admin stop survival
./rift admin servers
./rift admin backup survival
./rift admin backups survival
./rift admin backups
```

Wait for `state` to become `stopped` before requesting a backup. A successful command response means the job was accepted. Poll `backups survival` until `job` returns to `idle`. Check `last_error` and the newest snapshot ID. The list includes the creation time in Unix seconds, content size in bytes and file count. Authenticated operators can also read `GET /api/backups` and `GET /api/backups/survival`.

A schedule backs up eligible stopped servers when their newest snapshot reaches the configured age. A previously provisioned server with no snapshot is due immediately. Running games continue normally. A due backup waits until the game stops. A failed scheduled operation is retried after 15 minutes. A manual request can run sooner.

## Restore a snapshot

Check that the listed server and snapshot match the world you intend to restore. Make a separate backup of any current changes you want to keep. Choose one of these commands, replacing the example ID with a value from the list.

```sh
./rift admin restore survival latest
./rift admin restore survival 1798241911846
```

Omitting the ID also selects the latest snapshot. Wait for the job to finish, check `last_error`, then start the server.

```sh
./rift admin backups survival
./rift admin start survival
```

Rift extracts the archive into a private sibling directory. It verifies the instance identity, entry types, relative paths, configured size limits, file counts, ownership marker and SHA-256 digest before replacing the live directory. A failed validation leaves the live tree intact. Only ordinary files and directories are supported. Symbolic links and special files cause the job to fail. Executable files keep their owner execute bit. Other file metadata, extended attributes and filesystem permissions are not preserved.

During installation Rift renames the old tree to `.rift-rollback-<name>` beside the server and moves the verified copy into place. It rolls back if installation fails. If the process is interrupted between those renames, the next startup can put the owned original back. If both directories remain, inspect the rollback directory before moving it aside. Rift refuses another restore while it exists.

## On-disk format and retention

Each `<repository>/<server>/<id>.rfb` is a self-contained, uncompressed archive. Its header binds it to the server name, template, backend address and resolved working directory. Keep those settings stable to use the snapshot. Its SHA-256 digest detects corruption. Keep the repository trusted and restrict write access to the operating account.

Rift writes a temporary file, syncs and verifies it, then publishes it by rename. Only after publication does Rift prune older recognized snapshots for the same instance beyond `keep`. Removing a group member leaves archived files intact. Re-register it with the same identity and working directory to use its snapshots. If an abrupt shutdown leaves a `.rift-write-*` or `.rift-restore-*` staging path, examine it while Rift is stopped before cleaning it up.

## Mirror snapshots to S3

Add `s3` inside the `backups` table to mirror completed snapshots to an
existing S3 bucket. Keep the local repository. Rift uses it to verify the
archive before upload and to stage downloads before restoring them.

```lua
backups = {
    directory = "backups",
    keep = 7,
    s3 = {
        bucket = "my-rift-backups",
        region = "eu-central-1",
        prefix = "production/bravo/",
        access_key_env = "RIFT_BACKUP_ACCESS_KEY",
        secret_key_env = "RIFT_BACKUP_SECRET_KEY",
        -- session_token_env = "RIFT_BACKUP_SESSION_TOKEN",
    },
},
```

Set those environment variables for the proxy process. Use a distinct
prefix per owner. The service needs to list the prefix, read, write and
delete the snapshot objects, and abort multipart uploads. Provision the
bucket separately. Keep its contents private. Rift sends ordinary
uncompressed archives, so configure any required encryption at rest on
the object store. The archive digest detects damage. A writer with access
to the bucket could also replace the digest.

| Field | Behavior |
| --- | --- |
| `bucket` | Required bucket name of 3 to 63 lowercase letters, digits, periods or hyphens |
| `region` | Signing region, default `us-east-1` |
| `prefix` | Optional UTF-8 path of up to 511 bytes. Rift appends a slash when needed |
| `endpoint` | Optional HTTPS origin for an S3-compatible service, for example `https://storage.example.org:9000`. Plain HTTP is restricted to loopback |
| `ca` | Private CA certificate in PEM format for an HTTPS endpoint, relative to the configuration directory. Omit for system trust roots |
| `path_style` | Defaults to true for custom endpoints. Otherwise Rift uses a bucket subdomain of `s3.REGION.amazonaws.com` |
| `access_key_env`, `secret_key_env` | Environment variable names. Defaults are shown above |
| `session_token_env` | Set for temporary credentials. Restart with fresh credentials before they expire |
| `timeout_ms` | Per-request timeout, from 250 to 600000 ms. Defaults to 120000 ms |

Rift signs requests with AWS Signature Version 4. Set the correct region
and keep the host clock synchronized. Rift checks the endpoint's name
and certificate chain. A private CA applies only to the backup endpoint.
The configuration check validates the settings and credentials locally.
It does not issue bucket requests.

Rift writes objects under
`PREFIX/snapshots/SERVER/IDENTITY/ID.rfb`. The identity is derived from
the same fields as the local archive header. The object keys never contain
a user-supplied filename. Uploads above 16 MiB use multipart requests.
If a part or completion fails, Rift tries to abort the upload. A storage
lifecycle rule can clean up incomplete uploads left by a crash.

After an upload, Rift lists all pages for this identity and checks that
the new object appears before deleting excess snapshots. Local and remote
retention each use `keep`. Versioned buckets can retain older object
versions according to the provider's rules. Rift accepts up to 64 pages
of 128 keys and 2,048 matching snapshots in a scan. A failed or incomplete
listing prevents pruning. An upload failure leaves the local archive in
place. Inspect `last_error`, correct the cause and retry the upload.

### List, retry and restore

Run these commands on the owner while the server is stopped. Wait for
`job` to return to `idle` and check `last_error` after each operation.

```sh
./rift admin backup survival refresh
./rift admin backups survival
./rift admin backup survival upload latest
./rift admin restore survival s3 latest
```

Use a specific decimal ID in place of `latest` to upload or restore one
snapshot. The **Backups** page provides the same actions. A refresh reads
the remote list without pruning it. The API returns `s3.refreshed` and
`s3.snapshots` alongside the local snapshots. A remote restore can work
with an empty local catalogue. It still needs the owned server directory,
matching identity and a free backend port. The download is checked against
the configured limits and the full archive digest before installation.
The temporary archive is removed after the restore.
