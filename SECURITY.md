# Reporting a security issue

Use the repository's [private vulnerability report form](https://github.com/Jotrorox/rift/security/advisories/new).
Include the output of `rift --version`, the target operating system and CPU,
the configuration needed to reproduce the issue, the affected interface and
what you expected Rift to do. Redact forwarding secrets, operator tokens,
private keys, player data and any filesystem paths that reveal private
information. Keep the report private while maintainers investigate.

## Operating assumptions

The local starter trusts player names. Before exposing a Minecraft listener,
read the [authentication guide](docs/authentication.md) and
[deployment checklist](docs/hardening.md). Restrict access to backend
listeners, operator credentials, managed process configuration and data
directories. The dedicated metrics listener is unauthenticated.

Treat configuration authors as operators. A configuration can select
executables for managed servers, grant plugin capabilities and redirect
traffic. Use a dedicated operating-system account and review changes to
the configuration, plugins and templates. Keep separate backups of world
data and cluster state before making irreversible changes.

Build the proxy and component host from the same source revision with the
compiler recorded in [gyr.version](gyr.version). Check any downloaded
archives against the checksum file from the intended release.
