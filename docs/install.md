# Installation

`rift` runs the proxy and its operator CLI. Keep the optional workers in the
same directory as the proxy. Use `rift-component` for [Wasm](plugins.md)
or [trusted LuaJIT workers](plugins-lua.md)
and `rift-database` for [SQL storage](database.md). A deployment without
those features needs only `rift`. The web interface, Lua interpreter, starter
configuration and translation data are embedded.

## Use a distribution

Select the archive for your operating system and CPU.

| Host | Archive suffix | Programs |
| --- | --- | --- |
| Linux x86-64 | `linux-x86_64.tar.gz` | `rift`, `rift-component`, `rift-database` |
| Linux ARM64 | `linux-aarch64.tar.gz` | `rift`, `rift-component`, `rift-database` |
| Linux x86-64, static | `linux-x86_64-musl.tar.gz` | `rift`, `rift-component`, `rift-database` |
| Linux ARM64, static | `linux-aarch64-musl.tar.gz` | `rift`, `rift-component`, `rift-database` |
| macOS Apple silicon | `macos-aarch64.tar.gz` | `rift`, `rift-component`, `rift-database` |
| Windows x86-64 | `windows-x86_64.zip` | `rift.exe`, `rift-component.exe`, `rift-database.exe` |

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
The optional LuaJIT runtime needs a LuaJIT 2.1 executable on the host.
Daily and weekly prereleases are built only when that channel has new
commits. A nightly uses the source tree's development version, so identify
it by its tag and checksum.

### Verify a download

Obtain the checksum from the intended release and compare it with your
download. Use the actual filename in place of the sample below. The local
package command also produces an individual `.sha256` file for each archive.

```sh
sha256sum rift-1.0.0-gyr-linux-x86_64.tar.gz
# On macOS
shasum -a 256 rift-1.0.0-gyr-macos-aarch64.tar.gz
```

On Windows use `Get-FileHash -Algorithm SHA256` in PowerShell. Extract into a
new directory, keeping the proxy and workers from the same build.
You can run them in place or copy them onto your path.

## Build from source

On a Linux or Apple silicon macOS development machine, install Git, Make,
a C11 compiler, Meson, Ninja, tar, patch and a POSIX shell. For example, on a
Debian-family machine with a current Meson package, install `build-essential`,
`git`, `meson`, `ninja-build`, `patch` and `ca-certificates`. On macOS, use the
command-line developer tools and install Meson and Ninja.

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
them in zero-initialized memory without materializing every element. Run
`./scripts/bootstrap-gyr --path` to print the cached executable path.
An override such as `make GYR=/absolute/path/to/gyr build` needs a compiler
with the same changes.

Make prepares a project-local copy of the standard library under
`build/.rift-std/` for both compiler choices. The [TLS fix](../scripts/gyr-tls-ip.patch)
checks literal addresses against IP certificate entries and omits DNS
server names on those connections. It uses the proxy's [address parser](../src/proxyproto/address.gyr).
The private copy includes the [I/O capacity patch](../scripts/gyr-io-capacity.patch),
[255-member Raft support](../scripts/gyr-raft-members.patch),
the worker's [WASI file support](../components/support/wasi_files.gyr)
and a [QUIC receive buffer patch](../scripts/gyr-quic-poll.patch).
Each UDP socket reuses a 64 KiB buffer across polls. This avoids clearing
the whole buffer every time an idle route checks for new data.
The original compiler and standard library stay unchanged. Use the Make
targets so all programs and tests pick up the same library.

Build a different target into its own directory to preserve the native
executables.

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
name resolver and POSIX threads for the proxy and database worker. It
preserves Gyr's executable addresses and checks the thread-local storage
layout for each CPU. The component worker already uses Linux system calls
directly. The build rejects any output with a dynamic loader or shared
library dependency. The archive verifier repeats these checks on the
extracted programs and confirms that the two workers match their roles.

Run `python3 tests/musl.py linux-x86_64 build/linux-x86_64-musl` to check a
build, substituting `aarch64` for `x86_64` on ARM64. On a matching Linux
host this also starts the proxy with a Wasm component and a SQLite database.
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
for example `[::1]:25566`. Backend DNS names resolve at configuration load
and reload. Rift tries up to 16 addresses in resolver order within the
connection deadline.

## Direct routing

For a local test without Lua, run the proxy with a listen address, a default
backend and optional hostname rules.

```sh
./rift 127.0.0.1:25565 127.0.0.1:25566 \
  'creative.localhost=127.0.0.1:25567' '*.games.localhost=127.0.0.1:25568' \
  --metrics 127.0.0.1:9090 --max-connections 256 --translation auto
```

Direct routing uses offline identities. The default assumes the backend uses
the requested protocol. `--translation auto` and `on` enable discovery.
`off` disables translation. Use a Lua file for authentication, explicit
backend versions, health checks, plugin hooks and live reload.
