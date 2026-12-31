# Git templates and server software

A [managed server or service group](managed-servers.md#provision-from-a-local-template) can seed a world from local files, a Git checkout, a downloaded server jar or a combination of these. Rift fetches missing assets when it first prepares a **new** working directory. Running `rift check`, loading a configuration and listing templates leave remote services untouched.

## Configure a template

This example takes two configuration layers, a plugin and a map from the same Git repository. The placeholders for the repository and its contents need to match your own deployment.

```lua
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = { lobby = { address = "127.0.0.1:25566", version = "1.21.8" } },
    routes = { public = "lobby" },
    admin = { listen = "127.0.0.1:9091" },

    template_storage = "local/templates",
    software_cache = "local/versioncache",
    template_sources = {
        network = { git = "ssh://git@git.example.org/team/servers.git", ref = "main" },
    },
    templates = {
        hub = {
            source = "network",
            configs = { "common", "lobby/settings" },
            plugins = { "plugins/Hub.jar" },
            map = "lobby/map",
            software = { type = "paper", version = "1.21.8" },
        },
    },
    managed_servers = {
        lobby = {
            directory = "servers/lobby",
            template = "hub",
            memory_mb = 2048,
            start_on_connect = true,
        },
    },
}
```

Install the Java version required by the server on each game host. Supply an accepted `eula.txt` in the template, or set `accept_eula = true` only after accepting the [Minecraft EULA](https://aka.ms/MinecraftEULA). Treat templates and jars as trusted code. They run under the account that starts Rift.

Each host accepts up to 64 Git sources and 64 templates. Names may contain up to 32 ASCII letters, digits, dots, underscores or hyphens and must start with a letter or digit. Git source names must also be unique ignoring case.

Relative storage paths start at the configuration directory. Keep the two storage roots separate from each other, game directories, backups, keeper credentials and Rift state. Use private directories writable by the service account.

## Select files from Git

Set `template_sources.NAME.git` to an HTTPS or SSH URL, `user@host:path`, or a local `file:///absolute/path`. Use the default branch by omitting both selectors, set `ref` to a branch or tag, or pin `rev` to a full commit ID of 40 or 64 hex digits. A pin must match the fetched commit.

With `source = "network"`, paths in `directory`, `configs`, `plugins`, `map` and `server_jar` are relative to that checkout. Use `directory = "."` to copy the whole tree. This also happens by default when `source` is the only file selection. To combine several checkouts and local files, omit `source` and use paths such as `configs = { "local/templates/network/common", "assets/local" }`. Rift recognizes paths under each configured checkout. See the [copy order and storage policies](managed-servers.md#provision-from-a-local-template).

Install Git on the game host. Configure private repository access for the service account using its Git credential helper, SSH key or agent, and known hosts. Rift passes through `HOME`, `XDG_CONFIG_HOME`, `SSH_AUTH_SOCK` and `GIT_SSH_COMMAND` when present. Interactive credential prompts are disabled. Keep tokens out of URLs.

Rift performs a shallow fetch in a private directory. It exports ordinary files and directories, materializes symbolic links as files containing their targets, and skips submodule checkout. The exporter rejects reserved ownership records. Git metadata and the local `.rift-source` marker stay outside the game directory.

A successful sync replaces the entire checkout under `template_storage/NAME`. Edit the repository itself. Failed fetches keep the last published tree. Rift refuses to replace an unrecognized directory. Retain the ownership marker when moving or restoring data, and keep the configured absolute checkout path unchanged.

With [distributed configuration](cluster-configuration.md), the leader
fetches Git sources for the group. Install Git and configure credentials
on each serving peer that can become leader. Other members install the
committed files under their own `template_storage` paths. A peer can
catch up after a restart without access to the repository. See
[publishing templates](shared-data.md#publishing-templates) for size
limits and concurrent changes.

## Choose a server jar

Use one of `server_jar = "assets/server.jar"` for a file or `software = { ... }` for a download. The default launcher runs `java -Xms1024M -Xmx1024M -jar server.jar nogui`. A managed server's `memory_mb` changes both heap sizes.

| Software type | Selection | Initial verification |
| --- | --- | --- |
| `paper`, `folia` | PaperMC Fill build for the Minecraft release | Published SHA-256 and size when supplied |
| `vanilla` | Mojang version manifest and server download | Published SHA-1 and size when supplied |
| `purpur` | Latest Purpur build for the release | HTTPS and an optional SHA-256 pin |
| `fabric` | Launcher for the Minecraft release with stable loader and installer versions | HTTPS and an optional SHA-256 pin |
| `url` | Exact `url` field | Required SHA-256 pin |

Catalogs default to `version = "latest"`. That follows the provider's release schedule and can download a version newer than Rift supports. For a live network, set an explicit [supported release](translation.md#choosing-a-backend-version) such as `version = "26.4.1"` in both the template's `software` table and the corresponding backend or service group. The download setting alone does not configure protocol translation.

In **Definitions → Templates**, choose a provider to see release suggestions. You can also type a release if the catalog is unavailable. Save a custom mirror before requesting suggestions from it.

With `servers` or `config` access, `GET /api/software/paper/versions` returns the provider `type` and an array of up to 200 stable `versions`, newest first. Substitute another provider for `paper`. The pinned `url` provider returns an empty list. Add `?template=NAME` to use the configured origin of an authorized template with the same provider. Rift caches successful lookups for ten minutes and downloads only metadata. A malformed catalog returns HTTP 502. An unavailable or busy installer can return HTTP 503.

To pin a particular build, specify a Minecraft version and its `sha256` as 64 hex digits. A pin cannot be combined with `latest`. If a catalog moves to a different build, refresh fails until its checksum matches the pin. For an immutable download under your control, use `software = { type = "url", url = "https://downloads.example.org/server.jar", sha256 = digest }`, where `digest` is the independently verified SHA-256 string. This type accepts neither `version` nor `origin`.

A catalog's optional `origin` selects a compatible mirror without a query string or trailing slash. The native client verifies TLS 1.3 against the host trust store. Plain HTTP is restricted to loopback mirrors. HTTPS redirects must stay on HTTPS. Limits are five redirects, 8 MiB per catalog response, 512 MiB per jar and ten minutes per install job. Pin mirrored artifacts whenever the provider lacks a published checksum.

Rift stores each completed download in `software_cache/TYPE-HASH/` with `server.jar`, `rift-software.json` and an ownership marker. The hash includes the provider, version, origin and pin. Templates with identical selections share a cache entry. Rift verifies the jar against its recorded SHA-256 and any pin before reuse. An altered jar or missing record triggers a new download. A failed refresh preserves the previous generation.

## Sync or download ahead of time

The server's `start_timeout_ms` includes provisioning and time spent waiting for other installs. Fetch large assets before routing players to a cold server.

```sh
./rift admin sync network
./rift admin download hub
./rift admin templates
./rift admin download hub refresh
```

The commands queue local work. `sync` fetches the configured Git revision again. `download` verifies an existing entry and fetches missing or corrupt bytes. Adding `refresh` requests a new download, including a new catalog lookup. Rift follows moving branches and release aliases only on a fresh fetch. It serializes jobs, shares work between simultaneous first starts, and rejects duplicate operator requests while an entry is busy.

Poll `templates` or `GET /api/templates` until `job` becomes `idle`, then check `last_error`. Each source reports its current commit. Software records include the resolved version, build, size, SHA-256 and download time in Unix seconds. `cached` reflects the last known record. Listing the inventory does not hash every jar. Use `download` to check the bytes on disk.

The inventory includes `sources`, `software` and `templates`. Each template lists its `name`, visible `groups` and `software` record, or `null` for local files. A [group-scoped operator](admin.md) sees only templates used by assigned groups and no Git sources.

With the `servers` grant, send an empty POST to `/api/templates/NAME/download` to verify or download the jar, or send `{"refresh":true}` to refresh it. Unscoped operators can also POST to `/api/template-sources/NAME/sync` with an empty body. Both routes return HTTP 202 when queued. Poll the inventory for completion.

- The [admin API](http.md) accepts these commands as text at `POST /api/command`. Listing requires `read` or `servers`. Mutations require `servers`.
- A running [Lua hook](lua.md#runtime-api) can call `rift.servers.sync("network")` or `rift.servers.download("hub", true)`. The optional boolean requests a refresh.
- [Messaging](messaging.md) offers `rift.control.templates`, `rift.control.sync` and `rift.control.download`. A successful mutation returns whether Rift accepted the job.

Each [game host](managed-peers.md) maintains its own software cache. Run
downloads on each host that prepares instances. With
`cluster.configuration = true`, one Git sync publishes the checkout to
all serving peers. Otherwise sync each host independently. Pin commits
and jars to use identical inputs everywhere.

Reload compatible Git and software changes when the installer is idle.
Changing a Git ref leaves the previous files in place and marks the
checkout as unsynced until the new selection is fetched. A running
server keeps its directory. Moving that directory requires a restart.
Existing persistent worlds retain their files. New instances and the
next ephemeral run use the updated assets.

## Generated settings

Rift sets the private backend address and port and disables backend online authentication. A supplied map uses `level-name=world`. Restrict access to game ports to trusted proxies.

For downloaded software, missing properties default to `white-list=false` and, with forwarding disabled, `enforce-secure-profile=false`. Paper, Folia and Purpur also receive forwarding settings when the template omits the corresponding files.

| Forwarding mode | Files created |
| --- | --- |
| `velocity` | `config/paper-global.yml` with proxy authentication mode and secret |
| `bungeecord` | `spigot.yml` with BungeeCord enabled |
| `bungeeguard` | `spigot.yml` and `plugins/BungeeGuard/config.yml` with the allowed token |

Rift writes credential files with mode `0600`. Protect any backups that include them. Supply the BungeeGuard plugin jar yourself when using that mode. With your own configuration files or a local jar, ensure the backend and proxy use matching forwarding settings.
