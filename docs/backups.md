# Backups and restores

Rift can back up a running or stopped persistent [managed server](managed-servers.md), including a game hosted by another [peer](managed-peers.md). Each snapshot describes the entire working directory. Files with identical contents share storage across snapshots of that server. You can also share file contents across games in the same repository. A controller can keep an independent copy for recovery after the owner goes offline.

## Configure a repository

Add `backups` to the root Lua table on each owner. Omit the table to disable backups. Restart Rift after changing the settings.

```lua
backups = {
    directory = "backups",
    keep = 7,
    interval_ms = 6 * 60 * 60 * 1000,
    save_commands = true,
    flush_timeout_ms = 60000,
    -- groups = { "survival" },
    max_bytes = 64 * 1024 * 1024 * 1024,
    max_files = 100000,
},
```

| Field | Default | Meaning |
| --- | --- | --- |
| `repository` | `"local"` without `s3`, `"mirror"` with it | Choose `"local"` for disk, `"mirror"` for disk plus S3, or `"s3"` for [S3 alone](#keep-snapshots-only-in-s3) |
| `directory` | `"backups"` | Local repository or S3 staging directory, relative to the Lua file or absolute |
| `deduplicate` | `false` | Set to `true` to [share identical file contents across games](#share-file-contents-across-games) |
| `keep` | `7` | Newest snapshots retained per server, from 1 to 1000 |
| `interval_ms` | `21600000` | Six hours. Set 0 for manual backups only, or 60000 to 2592000000 for a schedule between one minute and 30 days |
| `groups` | All | Limit scheduled backups to the named service groups. Manual requests still work for other persistent servers |
| `save_commands` | `true` | Ask a running game to pause and flush world saves for the duration of the local copy |
| `flush_timeout_ms` | `60000` | Time to wait for save confirmation and pending region writes, from 100 to 60000 ms |
| `max_bytes` | 64 GiB | Maximum combined file contents in one snapshot, from 1 byte to 1 TiB |
| `max_files` | 100000 | Maximum entries inspected per snapshot, from 1 to 1000000 |

Choose a dedicated repository outside the server directories. Keep the Lua configuration, registration state, other servers and template sources outside directories you plan to restore. Only one Rift process may hold the repository lock. Before pausing saves, Rift checks that the repository can hold a complete copy of the current world plus a 256 MiB reserve. A restore needs the same headroom beside the game. A move can need room for both cached transfer chunks and the expanded tree. Protect the repository with filesystem permissions. Its contents can include credentials, logs, player data and executable code.

A template creates an ownership marker during provisioning. For a manually prepared directory, start the server once with backups enabled. Rift writes `.rift-instance` when the game reaches readiness. If an unrelated marker already exists, Rift leaves it in place and refuses to replace the directory.

## Take a snapshot

Use an operator with the `backups` grant. The command accepts a job. Poll the catalog until `job` returns to `idle`, then check `last_error` and the newest ID.

```sh
./rift admin backup survival
./rift admin backups survival
./rift admin backups
```

A running game keeps its players. Rift sends `save-off` and `save-all flush` through the game console, including when a keeper owns the process. It waits for a new console reply of `Saved the game` or Pumpkin’s `Saved the world`. A timeout fails the job. Rift sends `save-on` even if flushing or copying fails, before uploading any data.

Pumpkin can acknowledge a save while its region writer is still running. After that reply Rift waits for one second without changes to region and world data files, then checks their sizes and modification times again after copying. For Linear worlds it also allows at least 32 seconds for the delayed writer. Keep the default timeout for these worlds. A timeout or a change during the copy leaves the earlier snapshots intact.

`flushed` records a successful console exchange and these checks. A proxy cannot inspect writes still queued in a game or its plugins. Stop the game for a fully quiescent copy. If a custom server lacks the save commands, stop it before taking a backup or set `save_commands = false` and arrange a consistent save yourself.

The snapshot includes regular files and directories. New snapshots preserve regular files' modification times and, on Unix, the ordinary owner, group and other permission bits. Older snapshots still restore their executable flag. Ownership, directory metadata, special permission bits and extended attributes are outside the archive. Rift skips symlinks and special files and reports up to 16 skipped paths for the most recent attempt. Changing files can interrupt a live backup. Rift accepts appends to the active server logs while copying their original length.

The [HTTP catalog](http.md#commands) reports the source `owner`, `live`, `flushed`, total `bytes` and `files`, `changed_bytes`, `new_objects` and the number `skipped`. Snapshot IDs are decimal Unix milliseconds. The schedule checks for due servers once a minute and retries a failed job after 15 minutes. A previously provisioned game with no snapshots is immediately due. Rift serializes backup, restore and repository maintenance work on each host.

## Keep a copy on a controller

Grant the controller access to the game on its [owner](managed-peers.md). Commands issued there for a delegated game run on that owner. To keep independent copies, also configure a `backups` repository on the controller. Give each writer a separate directory and S3 prefix. The owner and controller may use different storage and deduplication settings.

After a manual backup the controller requests the verified manifest and fetches only missing file contents, in parts of up to 512 KiB over the authenticated peer link. It also checks the owner catalog periodically to pick up scheduled snapshots or retry an interrupted transfer. Each controller applies its own retention limit. If the owner disconnects, the controller lists its own copies. Before retiring a host, check the controller's repository and `last_error` directly.

```sh
./rift admin backups survival --from-here
```

## Restore a snapshot

A restore replaces the entire game directory. Preserve newer work first. Wait until all players and pending connections have left. Rift blocks new starts and admissions, stops a running game, and restarts it after the job. A stopped game stays stopped.

```sh
./rift admin restore survival latest
./rift admin restore survival 1798241911846
./rift admin backups survival
```

Omit the ID to use the newest snapshot. Rift checks the server identity, file types, relative paths, configured limits, counts and SHA-256 digests in a private sibling directory. A failed validation leaves the live tree intact. The restored tree receives a fresh ownership marker and the game port is rebound when moving hosts.

During installation Rift renames the old tree to `.rift-rollback-<name>` beside the server and moves the verified copy into place. It rolls back if installation fails. If the process is interrupted between those renames, the next startup can put the owned original back. If both directories remain, inspect the rollback directory before moving it aside. Rift refuses another restore while it exists.

### Recover onto another peer

For a persistent instance with an eligible destination, first ensure the former owner cannot resume serving the same world. Ask the controller to send its own copy with `--from-here`, or let the destination read its configured repository. The `s3` argument selects the remote copy on a destination that also retains local snapshots. Pick one source for the recovery.

```sh
./rift admin restore survival latest --from-here --node charlie
./rift admin restore survival 1798241911846 --node charlie
./rift admin restore survival s3 latest --node charlie
```

The [placement operation](managed-peers.md) checks host authority, availability and process ownership. The destination stages and verifies the files before it becomes the owner. A controller sending its own snapshot needs enough local free space to unpack it.

## On-disk format and retention

Each `<repository>/<server>/<id>.rfb` is a binary manifest bound to the logical server name. By default file data lives under `<repository>/<server>/objects/<first two hex digits>/<sha256>`. Copy the complete repository for disaster recovery. A manifest alone cannot restore the files. Avoid reusing a retired server name for an unrelated game.

Rift publishes a completed manifest by rename after verifying the file contents and manifest digest. It checks the retained manifests before deleting expired snapshots and reclaims objects that no remaining snapshot needs. Corrupt manifests or incomplete catalog listings can prevent cleanup. Inspect staging paths left by an interrupted operation while Rift is stopped.

Removing a server leaves its snapshots intact. Use the same name to inspect its retained catalog or explicitly delete one ID or the entire set. Forgetting a snapshot also applies to configured S3 storage. Check the result on each host that holds an independent copy.

```sh
./rift admin backups survival
./rift admin backups forget survival 1798241911846
./rift admin backups forget survival all
```

### Share file contents across games

Set `backups.deduplicate = true` to store one copy of each unique file across all games in a repository. For example, ten servers using the same game JAR can share one copy. Each game keeps its own history, ownership checks and `keep` limit. A controller receiving a shared file must have access to a snapshot referencing that file.

The shared objects live under `<repository>/.rift-objects/AA/SHA256` locally and `PREFIX/objects/AA/SHA256` on S3. Preserve the hidden directory when copying a local repository. Each manifest records the layout it uses. Changing the setting affects new snapshots and leaves old ones readable in their original layout.

Before removing a shared object, Rift checks all other games' manifests in that repository, including retired games and snapshots outside the visible history. Incomplete listings, unreadable directories and damaged manifests can block cleanup for other games. Allow extra time and S3 read requests for this scan. Use one writer per repository.

## Mirror snapshots to S3

Add `s3` inside the `backups` table to mirror completed snapshots to an
existing S3 bucket. Keep the local repository. Rift uses it to verify each
manifest and its file data before upload and to stage downloaded manifests.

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

Set those environment variables for the proxy process. Give each independent writer its own
prefix. The service needs to list the prefix, read, write and
delete manifests and data objects, and abort multipart uploads. Provision the
bucket separately. Keep its contents private. Rift sends ordinary
uncompressed files, so configure any required encryption at rest on
the object store. Each digest detects damage. A writer with access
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

Rift uploads missing file contents under `PREFIX/objects/SERVER/AA/SHA256` and publishes `PREFIX/snapshots/SERVER/IDENTITY/ID.rfb` last. The identity is derived from the logical server name. An existing object with the expected size avoids a second upload. Transfers over 16 MiB use multipart requests. If a part or completion fails, Rift tries to abort the upload. A storage lifecycle rule can clean up incomplete uploads left by a crash.

After publication Rift lists all pages for this identity and checks that the new manifest appears before deleting excess snapshots. Local and remote retention each use `keep`. Versioned buckets can retain older versions according to the provider's rules. Rift accepts up to 64 pages of 128 keys and 2,048 matching snapshots in a scan. A failed or incomplete listing prevents pruning. An upload failure leaves the local snapshot available.

## Keep snapshots only in S3

Use the same bucket settings and credentials as for mirroring. Set `repository = "s3"` to keep completed snapshots only in the bucket. Choose a writable local directory with space for one full snapshot and the 256 MiB reserve.

```lua
backups = {
    repository = "s3",
    directory = "backup-staging",
    deduplicate = true,
    keep = 7,
    s3 = {
        bucket = "my-rift-backups",
        region = "eu-central-1",
        prefix = "production/bravo/",
    },
},
```

Rift stages the copy under `.rift-stage`, resumes game saves, uploads missing objects and publishes the manifest last. It clears the staged files after each attempt and on restart. A failed upload has no local snapshot to retry. Check the bucket with `backup SERVER refresh` and take another backup if necessary. Switching from mirroring leaves existing local snapshots untouched.

On startup Rift lists the bucket prefix and reads manifest metadata, including for retired servers. This happens in the background. Wait for `job` to become `idle` and check `s3.refreshed`. The usual `backups`, `restore`, `restore --node` and `backups forget` commands use S3 automatically. A replacement host can rebuild the catalog from the bucket with an empty staging directory. Repository-wide scans support up to 64 pages of 128 keys and 8,192 manifests under `PREFIX/snapshots/`.

## Refresh, retry and restore from S3

Run these commands on the owner or its authorized controller. Wait for `job` to return to `idle` and check `last_error` after each operation.

```sh
./rift admin backup survival refresh
./rift admin backups survival
./rift admin restore survival s3 latest
```

With mirroring, use `./rift admin backup survival upload latest` to retry an upload from the local repository. Substitute a decimal ID for `latest` to upload or restore one snapshot.

A refresh reads the remote list without pruning it. The API returns `s3.refreshed` and `s3.snapshots` alongside the primary catalog. A remote restore can work with an empty local catalog. Rift verifies each downloaded object against the manifest and checks the manifest digest before installing the staged game.
