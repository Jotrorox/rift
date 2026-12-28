# Monitoring Rift

Use [readiness](http.md#public-status) to decide whether to send new
players to a proxy. Use metrics to see what changed, then check the
[admin CLI](admin.md), [dashboard](http.md) and process log for details.

## Collect metrics

The authenticated interfaces require the `read` grant. They work without
opening a separate metrics listener.

```sh
rift admin metrics
rift admin metrics json
rift admin metrics json | jq '.samples[] | select(.labels.backend == "lobby")'
```

The first command prints Prometheus text. The JSON form includes a Unix
timestamp and a list of samples with a numeric value and a label object.
The sum of successful login durations includes fractional seconds.
The same formats are available at `GET /api/metrics` and
`GET /api/metrics.json` on the [authenticated HTTP API](http.md#http-api).
The dashboard's **Metrics** view filters by metric or label. For example,
enter `backend=lobby` to see just that backend.

For a local Prometheus collector, add these fields to the table returned
by the Lua configuration. Use different ports for the two services.
Reload the configuration to enable, disable or move either listener.
If Rift cannot bind a new address, the reload fails and the previous
listeners stay active. Update the collector's target after a successful
address change.

```lua
metrics = "127.0.0.1:9092",
status = { listen = "127.0.0.1:9090", ui = false },
```

```sh
curl --fail http://127.0.0.1:9092/metrics
curl --fail http://127.0.0.1:9090/status
curl --fail http://127.0.0.1:9090/ready
```

These listeners have **no authentication**. Keep the metrics address on
loopback or a trusted monitoring network. Metric labels reveal backend names.
The public status listener exposes aggregate counts and flags. Setting
`status.metrics = true` also exposes `/metrics` there.

A minimal scrape job for a collector running on the same host is shown below.

```yaml
scrape_configs:
  - job_name: rift
    scrape_interval: 15s
    metrics_path: /metrics
    static_configs:
      - targets: ["127.0.0.1:9092"]
```

## Interpret the results

A successful scrape proves the metrics service answered. Check `/ready`
separately. It returns HTTP 503 while startup, maintenance, shutdown,
permission synchronization, capacity or destination availability prevents
general admission. Keep a proxy in maintenance out of rotation without
treating the expected 503 as a crash.

Process counters ending in `_total` reset on restart. Use rates or increases
over an interval. Flags are 1 when set and 0 otherwise. Scrape each proxy
separately and retain an instance label.

| Question | Metrics | Interpretation |
| --- | --- | --- |
| Did the change go live? | `rift_uptime_seconds`, `rift_config_revision`, `rift_reloads_total`, `rift_reload_failures_total` | Compare the revision and uptime before and after deployment. A dry-run validation leaves reload counters unchanged. |
| Is admission paused? | `rift_maintenance`, `rift_draining` | Maintenance blocks new logins. Draining here means the proxy is shutting down. |
| Are connections filling up? | `rift_connections_active`, `rift_connection_limit`, `rift_connections_total`, `rift_connections_completed_total` | Active connections include pings and logins in progress. Completed connections include rejected sockets. |
| Why are attempts failing? | `rift_connections_rejected_total`, `rift_rate_limited_total`, `rift_logins_total`, `rift_login_failures_total`, `rift_authentication_failures_total` | Login attempts can end before a player joins. Rate limits cover both connection and login limits. Failure categories can overlap. |
| How full is this proxy? | `rift_players_active`, `rift_players_reserved`, `rift_player_limit` | Reserved slots include joined players and pending admissions. Compare reservations to the limit. |
| Are players waiting? | `rift_players_queued`, `rift_queue_expirations_total`, `rift_capacity_rejections_total` | Players in a transfer queue can remain active on their previous server. A refused reservation can lead to another backend attempt. |
| Is backend selection working? | `rift_backend_failures_total`, `rift_switches_total`, `rift_recoveries_total`, `rift_translated_sessions_total` | One failed backend attempt can be followed by a successful fallback. Recoveries also count as switches. |
| How much translation state is live? | `rift_translation_stages`, `rift_translation_buffer_bytes` | Number of active conversion steps, including pending transfers, and bytes of retained packet storage in 4 KiB pages. Both return to zero when all translated sessions close. |
| Are players receiving the same terrain? | `rift_terrain_cached_columns`, `rift_terrain_cache_hits_total` | Up to 64 recently decompressed columns and the cumulative number of times Rift skipped decompression. Uncompressed backends never record a hit. |
| Is the server list busy? | `rift_status_requests_total`, `rift_status_cache_hits_total`, `rift_status_cache_misses_total` | These measure Minecraft status traffic. Cache misses are recorded when caching is enabled. |
| Do large frames leave buffers allocated? | `rift_packet_buffer_bytes_released_total` | Cumulative bytes of oversized packet capacity returned when relays become idle. A partially received frame keeps its input buffer. |
| How much data is moving? | `rift_bytes_total` | The `direction` label is `client_to_backend` or `backend_to_client`. |
| Are hooks failing? | `rift_plugin_callbacks_total`, `rift_plugin_failures_total`, `rift_plugin_calls_total`, `rift_plugin_call_seconds`, `rift_plugin_restarts_total`, `rift_plugin_up` | Use the per-plugin call histogram and restart count to identify a slow or crashing plugin. Check `rift admin plugins` for per-worker counts. |

### Connection and transfer outcomes

The counters `rift_connections_proxy_rejected_total`,
`rift_connections_capacity_rejected_total`,
`rift_connections_route_rejected_total` and
`rift_connections_access_rejected_total` distinguish admission decisions.
`rift_connections_rate_limited_total` counts new socket throttles and
`rift_logins_rate_limited_total` counts throttled login attempts.
`rift_client_bytes_read_total` and `rift_client_bytes_written_total`
measure the game protocol on the client connection, including status
and login packets.

The player’s proxy increments `rift_player_transfers_total` when a player
enters a new world through a command, queue, plugin, operator action or
recovery. `rift_player_transfer_failures_total` counts failed operator
requests. A single failure can also increment
`rift_backend_connect_failures_total`, which counts failed lookups,
timeouts and refused backend connections. Compare
`rift_health_check_failures_total` with `rift_health_checks_total` for
scheduled health probes.

With replicated configuration, each proxy reports its installed revision,
last reload outcome and shared settings digest. Look for zero on
`rift_cluster_config_in_sync{peer="…"}` or one on
`rift_cluster_config_reload_failed{peer="…"}` and
`rift_cluster_config_shared_mismatch{peer="…"}`. Compare the age of the
last report in `rift_cluster_config_report_age_seconds` with the peer’s
connection status. A digest mismatch only applies once both proxies
are running the same committed revision.

On Linux, `rift_process_resident_memory_bytes` reports the proxy’s resident
memory from procfs. Check `rift_process_resident_memory_available` first.
Rift omits the byte count if it cannot read the value.

### Login latency and timeouts

`rift_login_duration_seconds` measures time from the start of a client session
until Rift admits the player to the first backend. It includes the handshake,
authentication, any queue wait and retries. Later world loading, transfers,
failed logins and status pings do not add samples. The histogram uses
cumulative upper bounds from one millisecond to two minutes and a final
`+Inf` bucket. This query gives the 95th percentile in seconds across proxies.

```promql
histogram_quantile(0.95, sum by (le) (rate(rift_login_duration_seconds_bucket[5m])))
```

Check `rift_backend_timeouts_total` alongside latency. A failed attempt can
time out on one server and still lead to a successful login on another.
The `phase` label identifies the expired deadline during initial admission
or transfer preparation.

| Phase | Operation |
| --- | --- |
| `connect` | Open the backend connection |
| `login` | Complete the backend login exchange |
| `configuration` | Prepare a world when crossing the configuration protocol boundary |
| `join` | Wait for the replacement world's Join Game packet for a legacy client |

```promql
sum by (phase) (increase(rift_backend_timeouts_total[10m]))
```

### Backends and managed servers

Use the `backend` label to separate destinations. A TCP health check only
tests reachability. Enable probes for external backends with the following
root field. Without probes, the status API reports `health_checks_enabled`
as false and backend `healthy` as `null`. The internal routing flag and
`rift_backend_healthy` start true until a different service supplies state.
After a reload, allow the thresholds to settle.

```lua
health = {
    interval_ms = 5000,
    timeout_ms = 1000,
    unhealthy_threshold = 2,
    healthy_threshold = 1,
},
```

- Compare `rift_backend_healthy` with `rift_backend_draining`. An intentional
  drain can make a healthy backend unavailable. Use `rift admin status` for
  effective availability, including service group and supervisor policy.
- Compare `rift_backend_players` with `rift_backend_capacity`. Zero capacity
  means there is no configured admission cap for that destination.
  The `backend` label for players, capacity, health and drain state follows
  the current instance name when a service group reuses a slot.
  `rift_backend_waiting` counts waiting players once per queue or group
  and keeps the group name when its members change.
- `rift_managed_running` and `rift_managed_reservations` describe each
  registered process. `rift_managed_starting` and `rift_managed_failed`
  count processes in those states. An idle server that starts on demand
  may be stopped by design. Check `rift admin servers`, `rift admin logs NAME`
  and `rift admin backups NAME` before restarting it.

### Permissions, messages and peers

| Service | Watch | Follow up |
| --- | --- | --- |
| [Permissions](permissions.md) | `rift_permissions_ready`, `rift_permissions_replicated`, `rift_permissions_revision`, `rift_permissions_save_failures_total`, `rift_permissions_import_failures_total` | Check `rift admin perms` for synchronization, destination rules and recent edits. |
| [Messaging](messaging.md) | `rift_bus_queued`, `rift_bus_queue_bytes`, `rift_bus_pending_acks`, `rift_bus_slow_consumers_total`, `rift_bus_dropped_total`, `rift_bus_storage_failed` | Inspect `rift admin bus`, `rift admin bus subscriptions` and `rift admin bus streams`. Check disk space and permissions if storage has failed. |
| [Cluster](clustering.md) | `rift_cluster_peers_connected`, `rift_cluster_peers`, `rift_cluster_lost_total`, `rift_cluster_raft_enabled`, `rift_cluster_raft_has_leader`, `rift_cluster_raft_ready`, `rift_cluster_raft_applied` | Inspect `rift admin cluster` on each peer. Only expect quorum when replicated state is enabled. |
| [Replication](clustering.md) | `rift_cluster_peer_up`, `rift_cluster_replication_lag`, `rift_cluster_proposal_seconds`, `rift_cluster_operations_total`, `rift_cluster_log_bytes` | Compare lag on the leader with peer link state and proposal latency. Check the per-peer `rift_cluster_bus_lost_total` counters for message loss. |
| [Configuration](cluster-configuration.md) | `rift_cluster_configuration_index`, `rift_cluster_configuration_installed`, `rift_cluster_configuration_ready` | Compare committed and installed indices on each host. Check `rift admin cluster configuration` for a conflict or rejected reload. |
| [Durable streams](messaging.md) | `rift_bus_streams_replicated`, `rift_bus_streams_unavailable` | Check the leader and `rift admin bus streams` before retrying a failed publish. |
| [Replicated queues](queues.md) | `rift_cluster_queue_ready`, `rift_cluster_queue_waiting`, `rift_cluster_queue_reserved` | Check that the local peer is registered and the cluster has quorum. Replicas report shared totals, so summing them can double-count players. |

## Example queries

These PromQL expressions show the share of local slots reserved, failed
reloads in the last ten minutes, and unhealthy backends outside a planned
drain. Adjust time windows and thresholds to your own traffic.

```promql
100 * rift_players_reserved / rift_player_limit
```

```promql
increase(rift_reload_failures_total[10m]) > 0
```

```promql
(rift_backend_healthy == 0) and (rift_backend_draining == 0)
```

## Logs and audit records

Capture the proxy's standard error for listener addresses, configuration
errors, revision changes, backend health transitions, Lua failures and
managed process events. Capture standard output too if your Lua code writes
there. On a host using a systemd unit named `rift`, inspect recent messages
with `journalctl -u rift --since '10 minutes ago' --no-pager`.

Set `RIFT_LOG_LEVEL` in the proxy environment to `error`, `warn`,
`info` (default) or `debug`. Debug includes backend joins by connection
ID. `RIFT_LOG_FORMAT=plain` is the default. Use `journal` for systemd
priority prefixes on each diagnostic line, with priorities 3, 4, 6 and 7
respectively. Invalid values stop startup. Restart to apply changes.
The diagnostic threshold leaves CLI output, audit records and connection
events intact.

Rift emits one JSON object per connection event on standard error in
either format. Use `connection_id` to correlate attempts with Lua events
and admin player listings. In a cluster the number includes the owning
peer ID and a short process tag. Include the timestamp when comparing
logs across restarts. Each record includes `timestamp_unix_ms`, elapsed `duration_ms`,
`listener`, `peer`, `stage`, `failure`, `error_kind` and `message`. The
`backend` and `backend_address` fields are null until a backend is known.
Protect these logs as they can include IP addresses and rejection text.

| Event | Interpretation |
| --- | --- |
| `connection_rejected` | Admission was refused. Rift logs at most 20 per second and reports the skipped count in `suppressed` on the next record of this type. Counters still include every rejection. |
| `connection_failed` | A handshake, login, routing or relay failure ended the connection. |
| `backend_attempt_failed` | One candidate failed. A fallback can still succeed. |
| `backend_switch_failed` | A transfer failed. Check the target name, error kind and the preceding attempts for the same connection. |
| `status_hook_failed` | The status hook failed and Rift can try another status source. |

- For a failed deploy, compare `rift admin status` with the last
  `reloaded configuration, revision` line and inspect any configuration
  error. A rejected file can remain on disk while the older revision runs.
- For a login problem, compare admission limits, maintenance, rate limiting,
  [authentication](authentication.md), destination permissions and backend
  logs. A TCP probe can succeed even if Minecraft login or forwarding fails.
- For operator activity, use `rift admin audit` or **Audit log** in the
  dashboard. The [private records directory](admin.md#records-on-disk)
  keeps JSON lines with the actor, action, target, time and HTTP status.
  An accepted asynchronous action can still fail later. Verify the resulting
  state in the relevant service.
