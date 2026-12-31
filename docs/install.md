# Installation

`rift` runs the proxy and its operator CLI. Keep the optional workers in the
same directory as the proxy. Use `rift-component` for [Wasm](plugins.md),
`rift-luajit` for [trusted LuaJIT workers](plugins-lua.md)
and `rift-database` for [SQL storage](database.md). A deployment without
those features needs only `rift`. The web interface, Lua interpreter, starter
configuration and translation data are embedded.

## Use a distribution

**Upgrading from the Rust proxy** requires a new configuration and separate
state. Keep the old binaries, configuration, plugins and data together for
rollback. Run `rift init` in an empty directory and follow the
[migration notes](../CHANGELOG.md#deployment-changes) before starting a cluster.

Select the archive for your operating system and CPU.

| Host | Archive suffix | Programs |
| --- | --- | --- |
| Linux x86-64 | `linux-x86_64.tar.gz` | `rift`, `rift-component`, `rift-luajit`, `rift-database` |
| Linux ARM64 | `linux-aarch64.tar.gz` | `rift`, `rift-component`, `rift-luajit`, `rift-database` |
| Linux x86-64, static | `linux-x86_64-musl.tar.gz` | `rift`, `rift-component`, `rift-luajit`, `rift-database` |
| Linux ARM64, static | `linux-aarch64-musl.tar.gz` | `rift`, `rift-component`, `rift-luajit`, `rift-database` |
| macOS Apple silicon | `macos-aarch64.tar.gz` | `rift`, `rift-component`, `rift-luajit`, `rift-database` |
| Windows x86-64 | `windows-x86_64.zip` | `rift.exe`, `rift-component.exe`, `rift-luajit.exe`, `rift-database.exe` |

The standard Linux proxy uses the glibc dynamic loader. Choose a static
archive for Alpine or a container without glibc. All Linux archives use
`epoll` and run in containers that disable `io_uring`. Install the system CA certificates if
you use online authentication, HTTPS or TLS database connections. The macOS executable is ad hoc signed.
No installer or system-wide service is required.

The [release downloads](https://github.com/Jotrorox/rift/releases) also
include a standalone proxy for each target, a source archive, the
[RiftPerms Paper plugin](permissions-backends.md), the
[standalone Java client](network-java.md) and a Maven repository ZIP.
Use the full target archive when deploying a database or plugin worker.
The full archive includes `rift-luajit` for trusted LuaJIT plugins and the
`RiftPerms` jar that [`permissions = true`](managed-servers.md#install-permissions)
copies to managed servers. Keep both beside `rift`.
Daily and weekly prereleases are built only when that channel has new
commits. A nightly uses the source tree's development version, so identify
it by its tag and checksum.

### Verify a download

Obtain the checksum from the intended release and compare it with your
download. Use the actual filename in place of the sample below. The local
package command also produces an individual `.sha256` file for each archive.

```sh
sha256sum rift-1.0.0-rc.1-linux-x86_64.tar.gz
# On macOS
shasum -a 256 rift-1.0.0-rc.1-macos-aarch64.tar.gz
```

On Windows use `Get-FileHash -Algorithm SHA256` in PowerShell. Extract into a
new directory, keeping the proxy and workers from the same build.
You can run them in place or copy them onto your path.

## Build from source

On a Linux or Apple silicon macOS development machine, install Python 3.11
or newer, Git, Make, a C11 compiler, Meson, Ninja, curl, tar, patch and a
POSIX shell. On a Debian-family machine with current Python and Meson
packages, install `build-essential`, `python3`, `git`, `meson`, `ninja-build`,
`curl`, `tar`, `patch` and `ca-certificates`. On macOS, use the command-line
developer tools and install Python, Meson and Ninja.

For a source build, budget about 8 GiB of available RAM and swap combined.
A cold cross-build of the Linux ARM64 proxy on Apple silicon used about
5 GiB at peak with the bundled compiler patch.
Run the Make targets serially on smaller builders. See
[performance](performance.md) for measuring the running proxy under your
own workload.

```sh
make build
./rift --version
```

The [bootstrap script](../scripts/bootstrap-gyr) reads [gyr.version](../gyr.version),
then looks for that commit in `$GYR_SOURCE` or `../gyr`. It can fetch the
commit directly from the Gyr repository if necessary. It builds in a temporary
directory and installs the compiler and libraries together under
`build/.gyr-<commit>-rift-<patch checksum>/`. It reads only committed content
from a local checkout. The [compiler patch](../scripts/gyr-compiler.patch)
increases program analysis limits and permits up to 96 data stacks.
It also recognizes zero-filled fixed arrays so the compiler can leave
them in zero-initialized memory without materializing every element. It also
copies into growing arrays with vector instructions instead of one element
at a time. Run
`./scripts/bootstrap-gyr --path` to print the cached executable path.
An override such as `make GYR=/absolute/path/to/gyr build` needs a compiler
with the same changes.

The [LuaJIT build script](../scripts/build-luajit.py) downloads the pinned
source archive with curl, checks its SHA-256 digest and caches the archive
and compiled interpreters in `build/luajit/`. For a first build offline,
provide a local Gyr Git checkout containing the pinned commit and the
original GitHub tarball for the script's `REVISION`. The same checksum
check applies to a local archive.

```sh
GYR_SOURCE=/path/to/gyr RIFT_LUAJIT_ARCHIVE=/path/to/LuaJIT.tar.gz make build
```

Make prepares a project-local copy of the standard library under
`build/.rift-std/` for both compiler choices. The [TLS fix](../scripts/gyr-tls-ip.patch)
checks literal addresses against IP certificate entries and omits DNS
server names on those connections. It uses the proxy's [address parser](../src/proxyproto/address.gyr).
The private copy includes the [I/O capacity patch](../scripts/gyr-io-capacity.patch),
[POSIX reload support](../scripts/gyr-sighup.patch),
[255-member Raft support](../scripts/gyr-raft-members.patch),
[Windows Raft storage and write-through renames](../scripts/gyr-raft-windows.patch),
the worker's [WASI file support](../components/support/wasi_files.gyr)
and a [QUIC receive buffer patch](../scripts/gyr-quic-poll.patch).
Each UDP socket reuses a 64 KiB buffer across polls. This avoids clearing
the whole buffer every time an idle route checks for new data.
The original compiler and standard library stay unchanged. Use the Make
targets so all programs and tests pick up the same library.

Build a different target into its own directory to preserve the native
executables. For a Linux cross-build, install Zig 0.17.1 and put `zig` on
your path or set `ZIG` to the executable. The Windows build uses
`x86_64-w64-mingw32-gcc` and the matching MinGW-w64 tools when available,
and otherwise uses Zig. Build the macOS distribution on Apple silicon.

```sh
make HOST=linux-x86_64 OUT=build/linux build
make HOST=linux-aarch64 OUT=build/arm64 package
make HOST=windows-x86_64 OUT=build/windows package
```

For a Linux host that permits `io_uring`, `make LINUX_WAKE=io_uring build`
selects that Gyr event source. The choice is fixed at build time.

Packaging needs Python 3.11 or newer. Use `make PYTHON=/path/to/python3.12 package`
to select a particular interpreter. See [development](development.md) for
the normal test and release checks.

### Static Linux builds

Install Zig 0.17.1 with its bundled musl sources and put `zig` on your path or set
`ZIG` to the executable. Use Python 3.11 or newer. Either target can be
cross-compiled on the same builder.

```sh
make HOST=linux-x86_64-musl OUT=build/linux-x86_64-musl package
make HOST=linux-aarch64-musl OUT=build/linux-aarch64-musl package
python3 scripts/verify-package.py dist/rift-*-linux-*-musl.tar.gz
```

The [build script](../scripts/build-musl) compiles all three Gyr programs.
The [link step](../scripts/link-musl.py) uses Zig's static musl startup code,
name resolver and POSIX threads. It preserves Gyr's executable addresses
and checks the thread-local storage layout for each CPU. The [LuaJIT build
script](../scripts/build-luajit.py) links the interpreter statically with
the same toolchain. The build rejects any output with a dynamic loader
or shared library dependency. The archive verifier repeats these checks on
the extracted programs and confirms the roles of the Gyr workers.

Run `python3 tests/musl.py linux-x86_64 build/linux-x86_64-musl` to check a
build, substituting `aarch64` for `x86_64` on ARM64. On a matching Linux
host this also starts the proxy with a Wasm component, a trusted LuaJIT
plugin and a SQLite database.
In minimal containers, provide `/proc`, writable state directories and the
usual resolver files under `/etc` for backend hostnames. Gyr reserves
virtual address space for connection slots and task stacks. If Linux
rejects startup with a memory allocation error, check the guest's memory
commit limit as well as available RAM.

## First connection

Start a Java Edition server that accepts local offline logins on
`127.0.0.1:25566`. Run the following in a fresh directory, or prefix
`rift` with the path to your binary. On Windows, use `.\rift.exe`.

```sh
rift init
rift check
rift --config rift.lua --watch
```

`init` refuses to overwrite an existing file. The [starter](../examples/rift.lua)
listens on `127.0.0.1:25565`. Connect a client that uses the backend's
protocol. An offline-mode warning is expected in this local example.
For a public listener, follow [authentication](authentication.md) first.

When `rift-database` is beside the proxy, `init` enables [SQLite](database.md).
The first start creates `rift.sqlite3` beside the configuration. Back it up
with the rest of the instance data. To keep addresses out of the player
directory, uncomment `players = { record_ip = false }` before the first login.
With the standalone proxy alone, `init` comments out the database setting
and reports that the directory lives in memory.

A listener port of `0` requests an available port. Rift prints its bound
address. Backend ports must be nonzero. IPv6 literals need brackets,
for example `[::1]:25566`. Rift resolves ordinary backend DNS names on each new
connection or health probe. An unused hostname can be offline at startup.
Rift tries up to 16 addresses in resolver order within the connection
deadline and rejects addresses that would loop back to its listeners.
Delegated game endpoints are checked and pinned when loading the cluster
configuration so the owner can verify the route.

## Check a deployment

Use the same account, working directory and environment as the service.

```sh
rift check rift.lua
rift check --strict rift.lua
```

Both commands evaluate the Lua configuration and validate its dependencies,
including TLS identities, required credentials, database records and saved
permissions. A plain check can run while someone else owns the ports.

`--strict` also tries each TCP and UDP bind, checks that stores and operator
records are writable, checks for colliding data and lock file names, and
runs SQLite's `PRAGMA quick_check`. It validates existing
Raft checkpoints offline and checks a distributed configuration against the
local deployment record. The write probe creates and immediately removes a
private temporary file. For [Linux resource limits](managed-servers.md),
Rift creates an empty child cgroup, checks control file access and removes
the child. It leaves the parent's controls untouched. The check leaves
missing stores and directories uncreated. It never starts a backend or
reserves a port for a future start.

After a successful start, Rift keeps a [deployment record](admin.md#records-on-disk)
beside the configuration. The strict check recognizes this controller's
live sockets and still probes newly requested addresses. It reports changes
that need a restart, including gameplay listeners, database
settings, broker identities and persistent storage. Those changes fail the
check while the controller runs and produce a warning after shutdown.
A running peer also reports quorum, connectivity, replication lag and pending
cluster configuration. Peer status can take a moment to reflect a reconnect.
An offline check cannot establish reachability. If the record is unavailable,
Rift reports that it has no previous deployment and checks the requested ports.

## Start a development proxy

To test a backend plugin against a temporary broker and permission store,
start your local game server on `127.0.0.1:25566` and run the following.

```sh
rift dev
```

Players connect to `127.0.0.1:25565` in offline mode. Rift creates the
`server.dev` backend principal with the [backend preset](permissions-backends.md),
player API and control access. It prints a JSON client configuration with
the actual QUIC address, TLS server name `localhost`, CA file and token
variable. Copy the configuration into your client, then export
`RIFT_DEV_TOKEN` in the environment that starts the backend plugin.

The terminal also shows the local administrator command and dashboard URL.
Use `RIFT_ADMIN_TOKEN` with `rift admin` and `RIFT_WEB_TOKEN` for the
dashboard. Set any of the three variables before launch to reuse a value.
Choose distinct tokens of 32 to 1,024 printable ASCII bytes without spaces.
Rift generates and prints only missing tokens. Keep the output private.

```sh
rift dev --server lobby --backend 127.0.0.1:25570 \
  --listen 127.0.0.1:0 --bus 127.0.0.1:0 --admin 127.0.0.1:0 --web off
```

By default the broker uses UDP 7443, the admin service uses TCP 9091 and
the dashboard uses TCP 8080, all on loopback. The operator endpoints must
stay on loopback. Set a listener port to `0` to choose a free port, or
pass `--web off` to disable the dashboard. Use `--dir PATH` to put the
private session directory under a different parent than `rift-dev/`.
Each run creates a fresh CA and server key. On normal shutdown Rift removes
its session directory and discards permission changes. After an abrupt
termination, remove the abandoned session directory yourself.

## Direct routing

For a local test without Lua, run the proxy with a listen address, a default
backend and optional hostname rules.

```sh
./rift 127.0.0.1:25565 127.0.0.1:25566 \
  'creative.localhost=127.0.0.1:25567' '*.games.localhost=127.0.0.1:25568' \
  --metrics 127.0.0.1:9090 --max-connections 256 --translation auto
```

To accept only named hosts, omit the default backend. For example,
`./rift 127.0.0.1:25565 play.localhost=127.0.0.1:25566` rejects logins
for every other hostname.

Direct routing uses offline identities and answers multiplayer menu pings
locally. Add `--backend-status` to forward those pings to the selected backend.
Rift discovers backend versions by default (`--translation auto` or `on`).
Use `--translation off` to disable discovery and translation. Use a Lua file
for authentication, explicit backend versions, health checks, plugin hooks
and live reload.
