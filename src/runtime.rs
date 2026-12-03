use crate::{
    admin::{self, Control},
    admission::{AddressSlot, Admission},
    events::Connection,
    health::{self, Health},
    metrics::{Active, Metered, Metrics, Player},
    network::Network,
    status,
};
use rift::{
    auth::Authenticator,
    config::{Config, Route},
    hooks::{ConnectionInfo, RouteDecision, Router},
    messaging::{Broker, BrokerConfig, Stream},
    players::PlayerRegistry,
    protocol::{Codec, Handshake, NextState, ProtocolVersion},
    routing::Routes,
    server_list::{Document, Ping},
    session::{Session, SessionEvent},
    text::{
        Profile,
        catalog::{self, Notice},
    },
};
use rift_permissions::{Tristate, Uuid};
use std::{
    collections::{BTreeMap, HashMap},
    io,
    net::SocketAddr,
    path::PathBuf,
    sync::{Arc, Mutex, Weak},
    time::{Duration, Instant},
};
use tokio::{
    io::AsyncWriteExt,
    net::{TcpListener, TcpStream},
    sync::{mpsc, watch},
    task::{JoinHandle, JoinSet},
    time::{Instant as Deadline, sleep, timeout, timeout_at},
};

const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(5);

enum Policy {
    Direct(String),
    Hostnames(Routes<String>),
}

/// See [`Snapshot::subject`].
pub struct StoreSubject<'a> {
    permissions: &'a rift::permissions::Authority,
    uuid: Option<Uuid>,
}

impl rift::config::AccessSubject for StoreSubject<'_> {
    fn in_group(&self, group: &str) -> bool {
        self.uuid
            .is_some_and(|uuid| self.permissions.in_group(uuid, group))
    }

    fn holds(&self, node: &str) -> bool {
        self.uuid
            .is_some_and(|uuid| self.permissions.check_active(uuid, node) == Tristate::True)
    }
}

pub struct Snapshot {
    pub config: Config,
    generation: u64,
    pub control: Arc<Control>,
    pub source: Option<Arc<str>>,
    pub revision: String,
    pub listener_addresses: BTreeMap<String, SocketAddr>,
    pub service_addresses: BTreeMap<String, SocketAddr>,
    pub addresses: Arc<Vec<SocketAddr>>,
    policies: BTreeMap<String, Policy>,
    router: Router,
    pub health: Health,
    cache: status::Cache,
    pub players: Arc<PlayerRegistry>,
    pub managed: rift::managed::ManagedServers,
    /// Node agents, shared by every generation; a reload that changes
    /// `nodes` updates them through [`rift::node::Nodes::reconfigure`].
    pub nodes: rift::node::Nodes,
    live: Arc<Mutex<Weak<Snapshot>>>,
    instance_sequence: Arc<Mutex<BTreeMap<String, u64>>>,
    pub(crate) instance_store: Option<Arc<rift::instance_store::Store>>,
    pub extensions: rift::extensions::Extensions,
    pub messaging: Broker,
    pub messaging_streams: Arc<HashMap<String, Stream>>,
    /// The `rift.perms.*` bus service, shared by every generation.
    pub perms: Arc<rift::permissions::control::Bus>,
    authenticator: Option<Arc<Authenticator>>,
    /// Also the secret a cluster peer's embedded node agent writes into new
    /// instances (`crate::cluster_runtime`).
    pub(crate) forwarding_secret: Option<Arc<[u8]>>,
}

impl Snapshot {
    pub fn new(config: Config, previous: Option<&Self>) -> io::Result<Self> {
        Self::build(config, previous, None)
    }

    /// The first snapshot, using the process-wide permission authority.
    fn first(config: Config, permissions: Arc<rift::permissions::Authority>) -> io::Result<Self> {
        catalog::install(config.text.clone());
        Self::build(config, None, Some(permissions))
    }

    fn build(
        config: Config,
        previous: Option<&Self>,
        permissions: Option<Arc<rift::permissions::Authority>>,
    ) -> io::Result<Self> {
        config.validate()?;
        // Before any worker of this generation can spawn a server.
        rift::managed::protect_secrets(&config);
        let mut policies = BTreeMap::new();
        for (listener, route) in &config.routes {
            let policy = match route {
                Route::Direct(name) => Policy::Direct(name.clone()),
                Route::Hostnames(patterns) => {
                    let mut routes = Routes::default();
                    for (pattern, name) in patterns {
                        routes.add_pattern(pattern, name.clone())?;
                    }
                    Policy::Hostnames(routes)
                }
            };
            policies.insert(listener.clone(), policy);
        }
        let messaging = match previous {
            Some(old) => old.messaging.clone(),
            None => Broker::new(config.messaging.as_ref().map_or_else(
                BrokerConfig::default,
                |settings| BrokerConfig {
                    subscription_capacity: settings.subscription_capacity,
                    max_payload_bytes: settings.max_payload_bytes,
                    max_subject_bytes: settings.max_subject_bytes,
                    max_subscriptions: settings.max_subscriptions,
                },
            ))
            .map_err(io::Error::other)?,
        };
        let extensions = rift::extensions::Extensions::with_permissions(
            &config,
            messaging.clone(),
            previous.map(|old| &old.extensions),
            permissions,
        )?;
        let router = previous
            .map_or_else(
                || Router::new(&config),
                |old| old.router.reconfigured(&config),
            )
            .with_messaging(messaging.clone())
            .with_plugins(extensions.plugins().clone());
        let forwarding_secret = config.forwarding.as_ref().and_then(|settings| {
            Some((settings.secret_env.as_ref()?, settings.mode.secret_name()?))
        }).map(|(secret_env, what)| {
            let secret = std::env::var(secret_env).map_err(|_| {
                io::Error::new(io::ErrorKind::InvalidInput, format!(
                    "forwarding.secret_env: set {secret_env} to the backends' {what} before starting Rift",
                ))
            })?;
            if secret.is_empty() || secret.len() > 1024 || secret.chars().any(char::is_control) {
                return Err(io::Error::new(io::ErrorKind::InvalidInput,
                    "forwarding.secret_env: secret must contain 1..=1024 bytes without control characters"));
            }
            Ok(Arc::<[u8]>::from(secret.into_bytes()))
        }).transpose()?;
        let authenticator = if config.authentication.online_mode {
            match previous
                .filter(|old| old.config.authentication == config.authentication)
                .and_then(|old| old.authenticator.clone())
            {
                Some(authenticator) => Some(authenticator),
                None => Some(Arc::new(Authenticator::new(config.authentication.timeout)?)),
            }
        } else {
            None
        };
        let perms = previous.map_or_else(
            || {
                let bus = Arc::new(rift::permissions::control::Bus::with_instances(
                    messaging.clone(),
                    extensions.permissions().clone(),
                    config.messaging.as_ref(),
                    config
                        .managed_servers
                        .values()
                        .chain(config.service_groups.values().map(|group| &group.server))
                        .filter_map(|server| server.messaging.as_ref())
                        .map(|grants| grants.subscribe.as_slice()),
                ));
                bus.install_directory();
                bus
            },
            |old| old.perms.clone(),
        );
        perms.set_commands(extensions.command_permissions());
        // One roster for every generation: the directory owns it, so it can
        // keep each record's visibility rule current.
        let players = previous.map_or_else(
            || extensions.players().roster().clone(),
            |old| old.players.clone(),
        );
        let nodes = previous.map_or_else(
            || rift::node::Nodes::new(messaging.clone(), &config),
            |old| old.nodes.clone(),
        );
        let managed = previous.map_or_else(
            || rift::managed::ManagedServers::with_nodes(&config, players.clone(), nodes.clone()),
            |old| old.managed.clone(),
        );
        let control = previous.map_or_else(
            || Arc::new(Control::with_states(managed.service_states().clone())),
            |old| old.control.clone(),
        );
        let health = Health::with_control(&config, control.clone());
        let live =
            previous.map_or_else(|| Arc::new(Mutex::new(Weak::new())), |old| old.live.clone());
        if previous.is_none() {
            // Transfers and dialog clicks that other cluster peers route to
            // this process's sessions; the directory outlives reloads.
            extensions
                .players()
                .set_session_hooks(Arc::new(admin::RemoteSessions::new(live.clone())));
        }
        Ok(Self {
            live,
            instance_sequence: previous
                .map_or_else(Arc::default, |old| old.instance_sequence.clone()),
            instance_store: previous.and_then(|old| old.instance_store.clone()),
            extensions,
            source: None,
            revision: "runtime".into(),
            listener_addresses: config.listeners.clone(),
            service_addresses: BTreeMap::new(),
            addresses: Arc::new(config.listeners.values().copied().collect()),
            config,
            authenticator,
            forwarding_secret,
            generation: previous.map_or(1, |old| old.generation + 1),
            control,
            policies,
            router,
            messaging,
            perms,
            messaging_streams: previous.map_or_else(
                || Arc::new(HashMap::new()),
                |old| old.messaging_streams.clone(),
            ),
            health,
            cache: status::Cache::default(),
            players,
            managed,
            nodes,
        })
    }

    /// Resolve a service group at admission time, ordering its instances by
    /// the group's `balance` while retaining the full list for
    /// startup/connect fallback.
    pub fn candidates(&self, destinations: &[String]) -> Vec<String> {
        let loads: BTreeMap<_, _> = self
            .managed
            .snapshot()
            .into_iter()
            .map(|server| (server.name, server.reservations.max(server.players)))
            .collect();
        let mut seen = std::collections::BTreeSet::new();
        destinations
            .iter()
            .flat_map(|destination| {
                let mut names = self.config.destination_names(destination);
                if let Some(group) = self.config.service_groups.get(destination) {
                    let limit = self.config.instance_capacity(destination);
                    group.balance.sort(&mut names, limit, |name| {
                        loads.get(name).copied().unwrap_or(0)
                    });
                }
                names
            })
            .filter(|name| seen.insert(name.clone()))
            .collect()
    }

    /// Whether a new attachment may target this backend: managed servers can
    /// be woken on demand, while unmanaged backends must pass health checks.
    pub fn reachable(&self, name: &str) -> bool {
        self.managed.can_connect(name)
            && (self.managed.is_managed(name) || self.health.available(name))
    }

    /// Whether a player may be sent to `backend` (a server or a service
    /// group): the configured access rules, then the dev mode of the
    /// service group it belongs to.
    pub fn admits(&self, backend: &str, username: &str, uuid: Option<Uuid>) -> bool {
        self.config
            .can_access(backend, username, &self.subject(uuid))
            && self.dev_admits(backend, uuid)
    }

    /// The permission store's view of a player for access rules: global
    /// nodes and the contexts the proxy knows for them. Without a UUID the
    /// player is in no group and holds nothing.
    pub fn subject(&self, uuid: Option<Uuid>) -> StoreSubject<'_> {
        StoreSubject {
            permissions: self.extensions.permissions(),
            uuid,
        }
    }

    /// Whether the player may log in during maintenance.
    pub fn bypasses_maintenance(&self, uuid: Option<Uuid>) -> bool {
        use rift::config::AccessSubject;
        self.config
            .maintenance_permission
            .as_deref()
            .is_some_and(|node| self.subject(uuid).holds(node))
    }

    /// Whether the player may use `/server` at all.
    pub fn may_use_server_command(&self, uuid: Option<Uuid>) -> bool {
        self.config.can_use_server_command(&self.subject(uuid))
    }

    /// Whether the player may transfer another player with `/server <server> <player>`.
    pub fn may_transfer_others(&self, uuid: Option<Uuid>) -> bool {
        self.config.can_transfer_others(&self.subject(uuid))
    }

    /// A group in dev mode admits only players granted its dev permission.
    pub fn dev_admits(&self, backend: &str, uuid: Option<Uuid>) -> bool {
        let group = match self.config.instances.get(backend) {
            Some(instance) => instance.group.as_str(),
            None if self.config.service_groups.contains_key(backend) => backend,
            None => return true,
        };
        if self.control.group(group).mode != rift::config::GroupMode::Dev {
            return true;
        }
        let node = rift::config::GroupMode::dev_permission(group);
        uuid.is_some_and(|uuid| {
            self.extensions.permissions().check_active(uuid, &node) == Tristate::True
        })
    }

    /// Change a service group's operator state. With an instance database
    /// the write goes there and `control` follows through the store's apply
    /// hook (see `Store::watch_states` in `serve`).
    pub fn update_group(
        &self,
        name: &str,
        change: impl FnOnce(&mut rift::config::GroupState),
    ) -> io::Result<rift::config::GroupState> {
        match &self.instance_store {
            Some(store) => store.update_group_state(name, change),
            None => self.control.update_group(name, change, |_| Ok(())),
        }
    }

    /// Change a node's schedule, through the instance database when there
    /// is one, as in [`Snapshot::update_group`].
    pub fn update_node(
        &self,
        name: &str,
        schedule: rift::config::NodeSchedule,
    ) -> io::Result<rift::config::NodeSchedule> {
        match &self.instance_store {
            Some(store) => store.set_node_schedule(name, schedule).map(|()| schedule),
            None => self.control.update_node(name, schedule, |_| Ok(())),
        }
    }

    /// Drop the schedule of nodes that are no longer configured, so a node
    /// configured again later starts active.
    pub fn prune_nodes(&self) {
        match &self.instance_store {
            Some(store) => {
                if let Err(error) = store.prune_node_schedules(self.config.nodes.keys()) {
                    log_error!("schedules of removed nodes not cleared: {error}");
                }
            }
            None => {
                self.control
                    .retain_nodes(|name| self.config.nodes.contains_key(name));
            }
        }
    }

    /// Drop the state of groups this configuration no longer defines, so a
    /// group defined again later starts active.
    pub fn prune_groups(&self) {
        match &self.instance_store {
            Some(store) => {
                if let Err(error) = store.prune_group_states(self.config.service_groups.keys()) {
                    log_error!("states of removed service groups not cleared: {error}");
                }
            }
            None => {
                self.control
                    .retain_groups(|name| self.config.service_groups.contains_key(name));
            }
        }
    }

    pub fn latest(self: &Arc<Self>) -> Arc<Self> {
        self.live
            .lock()
            .unwrap()
            .upgrade()
            .unwrap_or_else(|| self.clone())
    }
}

/// Rift's own server-list document: routed pings use `server_list` for their
/// hostname, then any `on_status` result applies. `None` means neither claimed
/// the ping, leaving the default or status-cache passthrough. Hook failures and
/// oversized results are logged and keep the static document.
async fn owned_status(
    snapshot: &Snapshot,
    listener: &str,
    handshake: &Handshake,
    backend: Option<&str>,
    mut document: Document,
    event: &Connection,
) -> Option<Document> {
    let maintenance = snapshot.control.maintenance(&snapshot.config);
    let mut owned = false;
    if let Some(list) = snapshot
        .config
        .server_list
        .as_ref()
        .filter(|_| backend.is_some())
    {
        document.apply(&list.entry(&handshake.hostname()), maintenance);
        owned = true;
    }
    if snapshot.router.has_status_hook() {
        let ping = Ping {
            listener: listener.to_owned(),
            hostname: handshake.hostname(),
            protocol: handshake.protocol,
            peer_addr: event.peer_addr(),
            backend: backend.map(str::to_owned),
            maintenance,
            online: document.online,
            max_players: document.max_players,
        };
        match snapshot.router.status(ping).await {
            Ok(Some(changes)) => match document.apply_override(changes) {
                Ok(()) => owned = true,
                Err(error) => event.emit("status_hook_failed", &error, Some(error.kind())),
            },
            Ok(None) => {}
            Err(error) => event.emit("status_hook_failed", &error, None),
        }
    }
    owned.then_some(document)
}

pub async fn handle(
    client: &mut TcpStream,
    listener: &str,
    snapshot: Arc<Snapshot>,
    addresses: &[SocketAddr],
    metrics: Arc<Metrics>,
    event: &mut Connection,
) -> io::Result<(u64, u64)> {
    event.stage = "client_setup";
    client.set_nodelay(true)?;
    // The accepted socket peer, or the client behind a trusted PROXY header.
    let peer = event.peer_addr();
    let peer_ip = peer.ip().to_canonical();
    let connection = ConnectionInfo {
        listener: listener.to_owned(),
        peer_addr: peer,
        local_addr: client.local_addr()?,
        default_backend: snapshot.router.default_backend(listener).map(str::to_owned),
    };
    event.stage = "on_route";
    let selected = match snapshot.router.route(connection).await {
        Ok(RouteDecision::Default) => None,
        Ok(RouteDecision::Backend(name)) => Some(name),
        Ok(RouteDecision::Reject { reason }) => {
            metrics.route_rejected.inc();
            event.reject(
                "route_rejected",
                reason.as_deref().unwrap_or("rejected by on_route"),
            );
            return Ok((0, 0));
        }
        Err(error) => {
            metrics.route_rejected.inc();
            event.route_error(&error);
            return Err(io::Error::other(format!("on_route: {error}")));
        }
    };
    event.stage = "handshake";
    event.failure = "handshake_error";
    let mut session: Session<_, TcpStream> = timeout(
        HANDSHAKE_TIMEOUT,
        Session::accept(Metered::new(client, metrics.clone())),
    )
    .await??;
    session.set_read_chunk_size(snapshot.config.limits.buffer_size);
    let is_status = session.handshake.next_state == NextState::Status;
    if !is_status {
        event.stage = "login_admission";
        let maintenance = snapshot.control.maintenance(&snapshot.config);
        let login_allowed = snapshot.control.logins.lock().unwrap().allow_generation(
            peer_ip,
            snapshot.config.login_rate_limit,
            snapshot.generation,
            Instant::now(),
        );
        // With a bypass node, maintenance is decided once the player's
        // identity is known; without one nobody gets that far.
        let maintenance = maintenance && snapshot.config.maintenance_permission.is_none();
        if maintenance || !login_allowed {
            let reason = if maintenance {
                metrics.access_rejected.inc();
                event.reject("maintenance", "network is in maintenance mode");
                Notice::LoginMaintenance
            } else {
                metrics.login_rejected.inc();
                event.reject("login_rate_limited", "login rate limit exceeded");
                Notice::LoginRateLimited
            };
            let _ = timeout(
                HANDSHAKE_TIMEOUT,
                session.disconnect_text(&catalog::notice(reason)),
            )
            .await;
            return Ok((session.client.io.sent, session.client.io.received));
        }
    }
    event.stage = "route";
    event.failure = "no_route";
    let use_initial = selected.is_none()
        && matches!(&snapshot.policies[listener], Policy::Direct(_))
        && !snapshot.config.network.initial.is_empty();
    let primary = match selected {
        Some(name) => Ok(name),
        None => match &snapshot.policies[listener] {
            Policy::Direct(name) => Ok(name.clone()),
            Policy::Hostnames(routes) => routes.select(&session.handshake.hostname()).cloned(),
        },
    };
    let unmatched = primary.is_err();
    let primary = match primary {
        Ok(primary) => primary,
        Err(_) if !is_status && snapshot.config.player_hooks() => snapshot
            .config
            .backends
            .keys()
            .chain(snapshot.config.service_groups.keys())
            .next()
            .unwrap()
            .clone(),
        Err(error) => {
            if is_status {
                timeout(HANDSHAKE_TIMEOUT, session.status_request()).await??;
                let default = Document::new(
                    session.handshake.protocol,
                    0,
                    snapshot.config.limits.max_connections as u64,
                    catalog::notice(Notice::StatusUnknownHost),
                );
                event.stage = "on_status";
                let document = owned_status(
                    &snapshot,
                    listener,
                    &session.handshake,
                    None,
                    default.clone(),
                    event,
                )
                .await
                .unwrap_or(default);
                event.stage = "status_response";
                let response = document.packet(status_profile(&session.handshake))?;
                timeout(HANDSHAKE_TIMEOUT, session.respond_status(&response)).await??;
            } else {
                let _ = timeout(
                    HANDSHAKE_TIMEOUT,
                    session.disconnect_text(&catalog::notice(Notice::LoginUnknownHost)),
                )
                .await;
            }
            return Err(error);
        }
    };
    event.backend = Some(primary.clone());
    event.backend_address = snapshot
        .config
        .backends
        .get(&primary)
        .map(|backend| backend.address().to_owned());
    event.failure = "io_error";
    if is_status {
        event.stage = "status_request";
        timeout(HANDSHAKE_TIMEOUT, session.status_request()).await??;
        let maintenance = snapshot.control.maintenance(&snapshot.config);
        // The public count: hidden players are not on the server list.
        let default = Document::new(
            session.handshake.protocol,
            snapshot
                .players
                .count_for(rift::players::Viewer::Public, None) as u64,
            snapshot.config.limits.max_connections as u64,
            catalog::notice(if maintenance {
                Notice::StatusMaintenance
            } else {
                Notice::StatusDefault
            }),
        );
        event.stage = "on_status";
        let owned = owned_status(
            &snapshot,
            listener,
            &session.handshake,
            Some(&primary),
            default.clone(),
            event,
        )
        .await;
        let mut response = owned
            .as_ref()
            .unwrap_or(&default)
            .packet(status_profile(&session.handshake))?;
        if let Some(settings) = snapshot
            .config
            .status_cache
            .filter(|_| owned.is_none() && !maintenance)
        {
            let packet = Codec::default().encode(&session.handshake.packet())?;
            let deadline = Deadline::now() + snapshot.config.limits.connect_timeout;
            event.stage = "status_cache_wait";
            let cached = async {
                if let Some(response) = snapshot.cache.get(listener, &primary, &packet) {
                    metrics.cache_hits.inc();
                    return Ok::<_, io::Error>(response);
                }
                let _fill = match snapshot.cache.fill_lock(
                    listener,
                    &primary,
                    &packet,
                    settings.max_entries,
                ) {
                    Some(lock) => Some(timeout_at(deadline, lock.lock_owned()).await?),
                    None => None,
                };
                if let Some(response) = snapshot.cache.get(listener, &primary, &packet) {
                    metrics.cache_hits.inc();
                    return Ok(response);
                }
                metrics.cache_misses.inc();
                let mut upstream = health::connect(
                    &snapshot.config,
                    &snapshot.health,
                    &primary,
                    addresses,
                    &metrics,
                    deadline,
                    event,
                )
                .await?;
                event.stage = "backend_setup";
                event.failure = "io_error";
                upstream.set_nodelay(true)?;
                let response = timeout_at(deadline, async {
                    event.stage = "handshake_write";
                    upstream.write_all(&packet).await?;
                    event.stage = "status_upstream";
                    upstream.write_all(&[1, 0]).await?;
                    status::frame(&mut upstream, settings.max_response_bytes).await
                })
                .await??;
                status::validate_response(&response)?;
                snapshot
                    .cache
                    .insert(listener, &primary, &packet, response.clone(), settings);
                Ok(Arc::new(response))
            }
            .await;
            match cached {
                Ok(cached) => {
                    response = rift::backend_version::status_for_client(
                        &snapshot.config,
                        &primary,
                        session.handshake.protocol,
                        status::response_packet(&cached)?,
                    )
                }
                Err(error) if error.kind() != io::ErrorKind::InvalidData => {
                    response = Document::new(
                        session.handshake.protocol,
                        0,
                        snapshot.config.limits.max_connections as u64,
                        catalog::notice(Notice::StatusUnavailable),
                    )
                    .packet(status_profile(&session.handshake))?;
                    // Connection failures have per-attempt diagnostics. Reads and
                    // timeouts are also reported, while the client gets a pong.
                    if !matches!(event.stage, "connect" | "dns") {
                        event.emit("backend_status_failed", &error, Some(error.kind()));
                    }
                }
                Err(error) => return Err(error),
            }
        }
        event.stage = "status_response";
        timeout(HANDSHAKE_TIMEOUT, session.respond_status(&response)).await??;
    } else {
        if let Err(error) = session.version() {
            let _ = timeout(
                HANDSHAKE_TIMEOUT,
                session.disconnect_text(&rift::text::reason(&error)),
            )
            .await;
            return Err(error);
        }
        if let Some(forwarding) = &snapshot.config.forwarding
            && session.handshake.protocol < forwarding.mode.minimum_protocol()
            && !snapshot.config.translation.enabled
        {
            // Velocity forwarding answers a login plugin request, which
            // arrived in 1.13; Velocity itself turns older clients away too.
            // With translation an older client can still join a backend that
            // is new enough, so the backend's version decides when it attaches.
            let reason = catalog::notice(Notice::LoginForwardingVersion);
            let _ = timeout(HANDSHAKE_TIMEOUT, session.disconnect_text(&reason)).await;
            return Err(rift::text::error(io::ErrorKind::Unsupported, reason));
        }
        let network_configured = snapshot.config.network != Default::default()
            || snapshot.config.player_hooks()
            || !snapshot.config.service_groups.is_empty();
        // Backend permission replicas need the player's snapshot before the
        // login reaches them, so the name is read first. A cluster peer
        // claims every login's name before any backend sees it: another
        // peer may admit the same name at the same moment.
        let tracked_login = snapshot.players.claims_before_backend(
            network_configured
                || !snapshot.config.managed_servers.is_empty()
                || snapshot.authenticator.is_some()
                || snapshot.perms.has_principals()
                || snapshot.config.maintenance_permission.is_some(),
        );
        let network_enabled = session.switch_supported() && network_configured;
        // Proxy-side checks see the dimension and game mode the backend sends.
        session.track_permission_contexts(snapshot.extensions.permissions().clone());
        if network_enabled {
            session.enable_network()?;
            session.enable_permission_commands(snapshot.extensions.permissions().clone());
        }
        if snapshot.config.network.bungeecord {
            session.enable_bungeecord();
        }
        session.set_signed_chat(snapshot.config.authentication.signed_chat);
        // A cluster peer's arrivals with the transfer intent may be players
        // another peer handed over: its backends see a login.
        session.set_transfers_as_logins(snapshot.players.clustered());
        let mut login_name = if tracked_login {
            match timeout(HANDSHAKE_TIMEOUT, session.read_login_start()).await {
                Ok(Ok(login)) => login.name,
                result => {
                    let error = match result {
                        Ok(Err(error)) => error,
                        Err(error) => error.into(),
                        _ => unreachable!(),
                    };
                    let _ = timeout(
                        HANDSHAKE_TIMEOUT,
                        session.disconnect_text(&catalog::notice(Notice::LoginInvalidStart)),
                    )
                    .await;
                    return Err(error);
                }
            }
        } else {
            String::new()
        };
        if let Some(authenticator) = &snapshot.authenticator {
            // Authentication finishes before access rules, duplicate reservations,
            // DNS or backend connection attempts can act on a claimed identity.
            event.stage = "authentication";
            event.failure = "authentication_failed";
            let result = timeout(
                snapshot.config.authentication.timeout,
                session.authenticate(authenticator),
            )
            .await;
            if let Err(error) = result.map_err(io::Error::from).and_then(|result| result) {
                let reason = if error.kind() == io::ErrorKind::PermissionDenied {
                    Notice::LoginAuthDenied
                } else if error.kind() == io::ErrorKind::InvalidData {
                    Notice::LoginAuthInvalid
                } else {
                    Notice::LoginAuthUnavailable
                };
                let _ = timeout(
                    HANDSHAKE_TIMEOUT,
                    session.disconnect_text(&catalog::notice(reason)),
                )
                .await;
                return Err(error);
            }
            login_name = session.authenticated_profile().unwrap().name.clone();
            session.set_forwarding(
                snapshot.config.forwarding.as_ref().unwrap().mode,
                snapshot.forwarding_secret.clone(),
                peer_ip,
            )?;
            event.failure = "io_error";
        }
        // The identity is now as confirmed as it gets, and no extension,
        // reservation or backend has seen the login yet.
        if snapshot.control.maintenance(&snapshot.config)
            && !snapshot.bypasses_maintenance(crate::network::expected_uuid(&session))
        {
            metrics.access_rejected.inc();
            event.reject("maintenance", "network is in maintenance mode");
            let _ = timeout(
                HANDSHAKE_TIMEOUT,
                session.disconnect_text(&catalog::notice(Notice::LoginMaintenance)),
            )
            .await;
            return Ok((session.client.io.sent, session.client.io.received));
        }
        let mut extension_selection = None;
        if snapshot.config.player_hooks() {
            if !session.switch_supported() {
                let reason = catalog::notice(Notice::LoginExtensionsVersion);
                let _ = timeout(HANDSHAKE_TIMEOUT, session.disconnect_text(&reason)).await;
                return Err(rift::text::error(io::ErrorKind::Unsupported, reason));
            }
            let mut context = rift::extensions::Context::authenticated(
                event.id(),
                session.authenticated_profile().unwrap(),
            );
            context.listener = listener.into();
            context.hostname = session.handshake.hostname().to_owned();
            context.peer_ip = peer_ip.to_string();
            context.protocol = session.handshake.protocol;
            context.default_server = (!unmatched).then(|| primary.clone());
            session.set_extension(snapshot.extensions.session(context).unwrap());
            // What a plugin set in an earlier session, so that even a
            // refused login is told why in the player's language.
            if let Some(extension) = &session.extension {
                rift::text::catalog::set_language(extension.context.language.as_deref());
            }
            let decisions = async {
                use rift::extensions::Action;
                let extension = session.extension.as_ref().unwrap();
                if let Action::Deny(reason) = extension.decision("login").await? {
                    return Err(rift::text::denied(reason));
                }
                match extension.decision("initial_server").await? {
                    Action::Deny(reason) => Err(rift::text::denied(reason)),
                    Action::Server(server) => Ok(Some(server)),
                    _ => Ok(None),
                }
            }
            .await;
            match decisions {
                Ok(selected) => extension_selection = selected,
                Err(error) => {
                    let reason = if error.kind() == io::ErrorKind::PermissionDenied {
                        rift::text::reason(&error)
                    } else {
                        catalog::notice(Notice::LoginExtensionFailed)
                    };
                    let _ = timeout(HANDSHAKE_TIMEOUT, session.disconnect_text(&reason)).await;
                    return Err(error);
                }
            }
        }
        let network = Network {
            snapshot: &snapshot,
            addresses,
            metrics: &metrics,
        };
        let login_uuid = crate::network::expected_uuid(&session);
        let candidate_result = if let Some(selected) = extension_selection {
            if snapshot.admits(&selected, &login_name, login_uuid) {
                Ok(snapshot
                    .candidates(&[selected])
                    .into_iter()
                    .filter(|name| snapshot.admits(name, &login_name, login_uuid))
                    .collect())
            } else {
                Err(rift::text::notice_error(
                    io::ErrorKind::PermissionDenied,
                    Notice::LoginNoAccess,
                ))
            }
        } else if unmatched {
            Err(rift::text::notice_error(
                io::ErrorKind::PermissionDenied,
                Notice::LoginUnknownHost,
            ))
        } else {
            network.initial_candidates(&primary, use_initial, &login_name, login_uuid)
        };
        let candidates = match candidate_result {
            Ok(candidates) => candidates,
            Err(error) => {
                event.reject("access_denied", &error.to_string());
                let _ = timeout(
                    HANDSHAKE_TIMEOUT,
                    session.disconnect_text(&rift::text::reason(&error)),
                )
                .await;
                return Err(error);
            }
        };
        // Reserve the name before contacting a backend, which might
        // otherwise evict the existing player as soon as a duplicate logs in.
        // The client's claimed UUID is never used as the confirmed identity.
        // In a cluster the claim waits for its commit; a fenced peer refuses.
        let mut name_reservation = if tracked_login {
            match snapshot.players.claim_name(&login_name, event.id()).await {
                Ok(reservation) => Some(reservation),
                Err(error) => {
                    let _ = timeout(
                        HANDSHAKE_TIMEOUT,
                        session.disconnect_text(&rift::text::reason(&error)),
                    )
                    .await;
                    return Err(error);
                }
            }
        } else {
            None
        };
        let mut deadline = Deadline::now() + snapshot.config.limits.connect_timeout;
        let mut current_backend = match network
            .connect_initial(&mut session, &candidates, &mut deadline, event)
            .await
        {
            Ok(name) => name,
            Err(error) => {
                // A player turned away for their Minecraft version is told so;
                // an outage keeps its details to the log.
                let reason = rift::text::shown(&error)
                    .filter(|_| error.kind() == io::ErrorKind::Unsupported)
                    .unwrap_or_else(|| catalog::notice(Notice::LoginUnavailable));
                let _ = timeout(HANDSHAKE_TIMEOUT, session.disconnect_text(&reason)).await;
                return Err(error);
            }
        };
        let entry_deadline = |current: &str, deadline: Deadline| {
            let remaining =
                candidates.len() - candidates.iter().position(|name| name == current).unwrap();
            Deadline::now() + deadline.saturating_duration_since(Deadline::now()) / remaining as u32
        };
        let mut phase_deadline = if network_configured {
            entry_deadline(&current_backend, deadline)
        } else {
            Deadline::now() + Duration::from_secs(30)
        };
        let mut login_complete = false;
        let mut client_closed = false;
        // Why a kicked player moved, shown once they are in the new world.
        let mut kick_notice: Option<rift::text::Text> = None;
        let mut player: Option<Player> = None;
        let mut registration = None;
        let mut registered_backend = String::new();
        let control = snapshot.control.clone();
        let mut admin_registration = None;
        let mut transfers: Option<mpsc::Receiver<admin::Transfer>> = None;
        let mut directory = None;
        // The locale the directory was last told, to tell it only changes.
        let mut published_locale: Option<String> = None;
        // The directory's language generation the session last looked at.
        let mut language_generation = snapshot.extensions.players().language_generation();
        let mut actions: Option<mpsc::Receiver<rift::extensions::PlayerAction>> = None;
        let mut transfer_reply: Option<admin::TransferReply> = None;
        // An administrator may select a backend added after this session's
        // snapshot. Keep its address without indexing the older configuration.
        let mut current_address = snapshot.config.backends[&current_backend]
            .address()
            .to_owned();
        let mut queue_tick = tokio::time::interval(Duration::from_secs(1));
        queue_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        // A header and footer from rift.players.tab_list, kept across switches.
        let mut tab_override: Option<rift::tab_list::Override> = None;
        let mut tab_override_revision = 0u64;
        let mut tab_synced = None;
        // Boss bars from rift.players.boss_bar, kept across switches.
        let mut boss_bars = std::collections::BTreeMap::new();
        let mut boss_bars_revision = 0u64;
        let mut boss_bars_synced = None;
        let mut tab_tick = tokio::time::interval(Duration::from_millis(500));
        tab_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        // Leaves with an error only where the session ends with one.
        let ended: io::Result<()> = async {
            loop {
                deliver_menu_events(&snapshot, &metrics, &mut session, &current_backend, event).await;
                let live_snapshot = snapshot.latest();
                let network = Network {
                    snapshot: &live_snapshot,
                    addresses: &live_snapshot.addresses,
                    metrics: &metrics,
                };
                if session.chat_chain_broken() && session.can_switch() {
                    // A chat hook dropped a signed packet. Before the backend
                    // sees the player's next one, it gets a login without their
                    // signing material.
                    match network
                        .reattach(&mut session, &current_backend, event)
                        .await
                    {
                        Ok(target) => {
                            current_address =
                                live_snapshot.config.backends[&target].address().to_owned();
                            current_backend = target;
                            phase_deadline = Deadline::now() + Duration::from_secs(30);
                            continue;
                        }
                        Err(error) => {
                            let reason = if error.kind() == io::ErrorKind::PermissionDenied {
                                rift::text::reason(&error)
                            } else {
                                catalog::notice(Notice::ConnectionLostNoFallback)
                            };
                            let _ = timeout(HANDSHAKE_TIMEOUT, session.disconnect_text(&reason)).await;
                            return Err(error);
                        }
                    }
                }
                event.stage = if transfer_reply.is_some() {
                    "transfer"
                } else {
                    match session
                        .client
                        .state
                        .phase(rift::protocol::Direction::Clientbound)
                    {
                        rift::protocol::State::Login => "login",
                        rift::protocol::State::Configuration => "configuration",
                        _ => "play",
                    }
                };
                event.failure = "io_error";
                event.backend = Some(current_backend.clone());
                event.backend_address = Some(current_address.clone());
                // Reaching configuration's finish acknowledgement alone is not enough:
                // a network player must receive the new world's Join Game as well.
                let playing = !client_closed
                    && session.client.state.settled(rift::protocol::State::Play)
                    && (!network_enabled || session.can_switch())
                    && !session.switch_in_progress();
                let extension_enabled = session.extension.is_some();
                let tab_enabled = playing
                    && session.tab_list_ready()
                    && (live_snapshot.config.tab_list.is_some()
                        || tab_override.is_some()
                        || session.tab_list_modified());
                let boss_bars_pending = playing
                    && session.tab_list_ready()
                    && boss_bars_synced != Some((session.boss_bar_revision(), boss_bars_revision));
                let forward = async {
                    if playing {
                        session.forward().await
                    } else {
                        match timeout_at(phase_deadline, session.forward()).await {
                            Ok(result) => result,
                            Err(_) if network_configured && !login_complete => {
                                Ok(SessionEvent::BackendFailed)
                            }
                            Err(error) => Err(error.into()),
                        }
                    }
                };
                let result = tokio::select! {
                    result = forward => result,
                    _ = queue_tick.tick(), if playing && extension_enabled && transfer_reply.is_none() => {
                        // The cancelled forward poll may already have observed a
                        // backend configuration transition, just as for admin input.
                        if !session.client.state.settled(rift::protocol::State::Play) {
                            phase_deadline = Deadline::now() + Duration::from_secs(30);
                        }
                        if !session.can_switch() { continue; }
                        let queued = session.extension.as_ref().unwrap().queued_target();
                        match queued {
                            Ok(Some(target)) => {
                                match network.switch_for(&mut session, &current_backend, &[target], event, "queue").await {
                                    Ok(target) => {
                                        current_address = live_snapshot.config.backends[&target].address().to_owned();
                                        current_backend = target;
                                        phase_deadline = Deadline::now() + Duration::from_secs(30);
                                    }
                                    Err(error) if error.kind() == io::ErrorKind::WouldBlock => {},
                                    Err(error) => {
                                        session.extension.as_ref().unwrap().leave_queue();
                                        if session.switch_in_progress() || session.backend().is_none() { return Err(error); }
                                        timeout(HANDSHAKE_TIMEOUT, session.send_text(&catalog::notice_with(Notice::QueueTransferFailed, &rift::text::Args::new().component("reason", rift::text::reason(&error).for_client(Profile::UNKNOWN).into_owned())))).await??;
                                    }
                                }
                            }
                            Ok(None) => {},
                            Err(error) => { timeout(HANDSHAKE_TIMEOUT, session.send_text(&rift::text::reason(&error))).await??; }
                        }
                        continue;
                    }
                    _ = tab_tick.tick(), if (tab_enabled || boss_bars_pending) && transfer_reply.is_none() => {
                        // The cancelled forward poll may already have observed a
                        // backend configuration transition; sync after the next join.
                        if !session.tab_list_ready() {
                            if !session.client.state.settled(rift::protocol::State::Play) {
                                phase_deadline = Deadline::now() + Duration::from_secs(30);
                            }
                            continue;
                        }
                        // A reconfiguration discarded the client's boss bars.
                        let boss_key = (session.boss_bar_revision(), boss_bars_revision);
                        if boss_bars_synced != Some(boss_key) {
                            timeout(HANDSHAKE_TIMEOUT, session.sync_boss_bars(&boss_bars)).await??;
                            boss_bars_synced = Some(boss_key);
                        }
                        if !tab_enabled {
                            continue;
                        }
                        // Rebuild the tab list only after something it shows has changed.
                        let tab_key = (
                            live_snapshot.players.generation(),
                            live_snapshot.generation,
                            session.tab_list_revision(),
                            tab_override_revision,
                        );
                        if tab_synced == Some(tab_key) {
                            continue;
                        }
                        let authority = live_snapshot.extensions.permissions();
                        let own = session.identity().and_then(|identity| identity.uuid).unwrap_or_default();
                        let holds = |node: &str| {
                            authority.check_active(rift_permissions::Uuid::from_bytes(own), node)
                                == rift_permissions::Tristate::True
                        };
                        let view = rift::tab_list::view(
                            &live_snapshot.players,
                            rift::players::Viewer::Player { uuid: own, holds: &holds },
                            live_snapshot.config.tab_list.as_ref(),
                            tab_override.as_ref(),
                            session.player_name().unwrap_or_default(),
                            &current_backend,
                            |server: &str| live_snapshot.config.instances.get(server).map(|instance| instance.group.as_str()),
                        );
                        timeout(HANDSHAKE_TIMEOUT, session.sync_tab_list(&view)).await??;
                        tab_synced = Some(tab_key);
                        continue;
                    }
                    action = async { actions.as_mut().expect("registered player").recv().await },
                        if playing && actions.is_some() && transfer_reply.is_none() => {
                        let Some(action) = action else { actions = None; continue; };
                        use rift::extensions::PlayerAction;
                        // The cancelled forward poll may already have observed a backend
                        // configuration transition. Drop the action rather than the session.
                        if !session.client.state.settled(rift::protocol::State::Play) {
                            phase_deadline = Deadline::now() + Duration::from_secs(30);
                            // Tab lists and boss bars are state and apply after the next join.
                            // Dialogs are dropped: configuration closes every screen.
                            // A menu's plugin learns that it was not shown.
                            if let PlayerAction::Menu(shown) = &action { session.menu_undeliverable(shown); }
                            if !matches!(action, PlayerAction::Kick(_) | PlayerAction::Handoff { .. } | PlayerAction::TabList(_) | PlayerAction::BossBar { .. }) { continue; }
                        }
                        match action {
                            PlayerAction::Message(text) => timeout(HANDSHAKE_TIMEOUT, session.send_text(&text)).await??,
                            PlayerAction::ActionBar(text) => timeout(HANDSHAKE_TIMEOUT, session.send_action_bar_text(&text)).await??,
                            PlayerAction::Title { title, subtitle, times } => {
                                // A client that cannot show titles keeps its session.
                                match timeout(HANDSHAKE_TIMEOUT, session.send_title(title.as_ref(), subtitle.as_ref(), times)).await? {
                                    Err(error) if error.kind() == io::ErrorKind::Unsupported => {}
                                    result => result?,
                                }
                            }
                            PlayerAction::Kick(reason) => {
                                let _ = timeout(HANDSHAKE_TIMEOUT, session.disconnect_text(&reason)).await;
                                break;
                            }
                            // A cluster peer that drains sends its players to another peer.
                            PlayerAction::Handoff { host, port, fallback } => {
                                let sent = matches!(timeout(HANDSHAKE_TIMEOUT, session.transfer_client(&host, port)).await, Ok(Ok(true)));
                                if !sent {
                                    let _ = timeout(HANDSHAKE_TIMEOUT, session.disconnect_text(&fallback)).await;
                                }
                                break;
                            }
                            // Forwarded plugin messages are addressed to a server, not to
                            // the player. Drop one that would reach a different backend.
                            PlayerAction::Forward { server, data } => {
                                if server == current_backend && session.bungeecord_ready() {
                                    timeout(HANDSHAKE_TIMEOUT, session.send_bungeecord(&data)).await??;
                                }
                            }
                            PlayerAction::TabList(custom) => {
                                tab_override = custom;
                                tab_override_revision += 1;
                            }
                            PlayerAction::BossBar { name, bar } => {
                                match bar {
                                    Some(bar) => { boss_bars.insert(name, bar); }
                                    None => { boss_bars.remove(&name); }
                                }
                                boss_bars_revision += 1;
                                if session.tab_list_ready() {
                                    timeout(HANDSHAKE_TIMEOUT, session.sync_boss_bars(&boss_bars)).await??;
                                    boss_bars_synced = Some((session.boss_bar_revision(), boss_bars_revision));
                                }
                            }
                            PlayerAction::Dialog { dialog, owner } => {
                                timeout(HANDSHAKE_TIMEOUT, session.show_dialog(dialog, owner)).await??;
                            }
                            PlayerAction::ClearDialog => {
                                timeout(HANDSHAKE_TIMEOUT, session.clear_dialog()).await??;
                            }
                            PlayerAction::Menu(shown) => {
                                timeout(HANDSHAKE_TIMEOUT, session.show_menu(shown)).await??;
                            }
                            PlayerAction::UpdateMenu(update) => {
                                timeout(HANDSHAKE_TIMEOUT, session.update_menu(update)).await??;
                            }
                            PlayerAction::CloseMenu { owner, id } => {
                                timeout(HANDSHAKE_TIMEOUT, session.close_menu(&owner, id.as_deref())).await??;
                            }
                            PlayerAction::EndMenus { owner, run } => {
                                timeout(HANDSHAKE_TIMEOUT, session.end_menus_of(&owner, run)).await??;
                            }
                            action @ (PlayerAction::Transfer(_) | PlayerAction::CommandTransfer(_)) => {
                                if !session.can_switch() { continue; }
                                // A `/server <server> <player>` transfer was checked by
                                // its sender's rift.command.server.others and ignores
                                // this player's access rules and group dev mode.
                                let switched = match action {
                                    PlayerAction::Transfer(target) => network.switch_for(&mut session, &current_backend, &[target], event, "extension").await,
                                    PlayerAction::CommandTransfer(target) => network.force_switch(&mut session, &current_backend, &[target], event).await,
                                    _ => unreachable!(),
                                };
                                let result = match switched {
                                    Ok(target) => Ok(Some(target)),
                                    // Denials and unavailable targets leave the player where they are.
                                    Err(_) if !session.switch_in_progress() && session.backend().is_some() && session.can_switch() => Ok(None),
                                    Err(error) => Err(error),
                                };
                                if let Some(target) = settle_switch(&network, &mut session, &current_backend, result, event).await? {
                                    current_address = live_snapshot.config.backends[&target].address().to_owned();
                                    current_backend = target;
                                    phase_deadline = Deadline::now() + Duration::from_secs(30);
                                }
                            }
                        }
                        continue;
                    }
                    request = async { transfers.as_mut().expect("registered player").recv().await },
                        if playing && transfers.is_some() && transfer_reply.is_none() => {
                        let Some(request) = request else { transfers = None; continue; };
                        // The cancelled forward poll may already have queued the
                        // backend's Start Configuration behind client backpressure.
                        if !session.client.state.settled(rift::protocol::State::Play) {
                            phase_deadline = Deadline::now() + Duration::from_secs(30);
                        }
                        if request.reply.is_closed() { continue; }
                        let target = &request.backend;
                        if !session.can_switch() || current_backend == *target {
                            let _ = request.reply.send(Err("transfer requires a joined Minecraft 1.8.9–26.3 player and a different backend".into()));
                            continue;
                        }
                        let name = session.player_name().unwrap_or_default();
                        let uuid = crate::network::expected_uuid(&session);
                        if snapshot.config.network.access.get(target).is_some_and(|access| !access.permits(name, &snapshot.subject(uuid)))
                            || !request.snapshot.admits(target, name, uuid)
                            || control.draining(&request.snapshot.config, target)
                            || !request.snapshot.reachable(target)
                        {
                            metrics.transfer_failures.inc();
                            let _ = request.reply.send(Err("target backend is unavailable or the player does not have access".into()));
                            continue;
                        }
                        if let Some(extension) = &mut session.extension
                            && let Err(error) = extension.before_transfer(target, request.reply.reason()).await {
                                metrics.transfer_failures.inc();
                                let _ = request.reply.send(Err(error.to_string()));
                                continue;
                            }
                        let target_network = Network {
                            snapshot: &request.snapshot,
                            addresses: &request.snapshot.addresses,
                            metrics: &metrics,
                        };
                        let lease = match target_network.prepare_transfer(&mut session, &current_backend, target, event).await {
                            Ok(lease) => lease,
                            Err(error) => {
                                metrics.transfer_failures.inc();
                                if let Some(extension) = &mut session.extension { extension.transfer_failed().await; }
                                let _ = request.reply.send(Err(format!("target transfer preparation failed: {error}")));
                                if error.kind() == io::ErrorKind::PermissionDenied || !session.can_switch() {
                                    return Err(error);
                                }
                                if session.backend().is_none() {
                                    let candidates = network.recovery_candidates(&current_backend);
                                    let recovered = network.switch(&mut session, &current_backend, &candidates, event).await?;
                                    current_address = live_snapshot.config.backends[&recovered].address().to_owned();
                                    current_backend = recovered;
                                    phase_deadline = Deadline::now() + Duration::from_secs(30);
                                    metrics.fallbacks.inc();
                                }
                                continue;
                            }
                        };
                        if request.reply.is_closed() {
                            if let Some(extension) = &mut session.extension { extension.transfer_failed().await; }
                            continue;
                        }
                        let deadline = Deadline::now() + Duration::from_secs(30);
                        let connect_deadline = deadline.min(Deadline::now() + request.snapshot.config.limits.connect_timeout);
                        let upstream = match request.snapshot.config.backends[target].connect_until(&request.snapshot.addresses, connect_deadline).await {
                            Ok(upstream) => upstream,
                            Err(error) => {
                                metrics.transfer_failures.inc();
                                metrics.backend_failures.inc();
                                if let Some(extension) = &mut session.extension { extension.transfer_failed().await; }
                                request.snapshot.health.record(target, false);
                                event.backend = Some(target.clone());
                                event.backend_address = Some(request.snapshot.config.backends[target].address().to_owned());
                                (event.stage, event.failure) = match error.stage {
                                    rift::routing::ConnectStage::Dns => ("dns", "dns_error"),
                                    rift::routing::ConnectStage::Connect => ("connect", "connect_error"),
                                };
                                event.emit("backend_attempt_failed", &error.error, Some(error.error.kind()));
                                let _ = request.reply.send(Err(format!("target connection failed: {}; player remains on the original backend", error.error)));
                                continue;
                            }
                        };
                        if control.draining(&request.snapshot.config, target) {
                            if let Some(extension) = &mut session.extension { extension.transfer_failed().await; }
                            metrics.transfer_failures.inc();
                            let _ = request.reply.send(Err("target backend started draining; player remains on the original backend".into()));
                            continue;
                        }
                        request.snapshot.health.record(target, true);
                        if let Err(error) = upstream.set_nodelay(true) {
                            if let Some(extension) = &mut session.extension { extension.transfer_failed().await; }
                            metrics.transfer_failures.inc();
                            let _ = request.reply.send(Err(format!("target socket setup failed; player remains on the original backend: {error}")));
                            continue;
                        }
                        event.stage = "transfer";
                        event.failure = "transfer_failed";
                        let protocol = match session.version() {
                            Ok(client) => rift::backend_version::protocol(&request.snapshot.config, target, client, target_network.addresses).await,
                            Err(_) => Ok(None),
                        };
                        let protocol = match protocol {
                            Ok(protocol) => protocol,
                            Err(error) => {
                                if let Some(extension) = &mut session.extension { extension.transfer_failed().await; }
                                metrics.transfer_failures.inc();
                                let _ = request.reply.send(Err(format!("target backend does not take the player's Minecraft version; player remains on the original backend: {error}")));
                                continue;
                            }
                        };
                        target_network.push_permissions(&session, target);
                        let result = timeout_at(deadline, session.connect_backend_as(upstream, protocol)).await;
                        match result {
                            Ok(Ok(())) => {
                                event.hold_managed_backend(target, lease);
                                current_backend = target.clone();
                                current_address = request.snapshot.config.backends[target].address().to_owned();
                                transfer_reply = Some(request.reply);
                                phase_deadline = deadline;
                                continue;
                            }
                            result => {
                                let error = match result { Ok(Err(error)) => error, Err(error) => error.into(), _ => unreachable!() };
                                if let Some(extension) = &mut session.extension { extension.transfer_failed().await; }
                                metrics.transfer_failures.inc();
                                if !session.switch_in_progress() && session.can_switch() {
                                    let _ = request.reply.send(Err(format!("transfer failed: {error}")));
                                    if session.backend().is_some() { continue; }
                                    if error.kind() != io::ErrorKind::PermissionDenied {
                                        // The old backend failed during preflight. Let
                                        // the ordinary recovery path choose an allowed hub.
                                        Ok(SessionEvent::BackendFailed)
                                    } else {
                                        return Err(error);
                                    }
                                } else {
                                    let _ = request.reply.send(Err(format!("transfer failed; session closed: {error}")));
                                    // Transition writes may be partial; close directly.
                                    return Err(error);
                                }
                            }
                        }
                    }
                };
                match result {
                    Ok(SessionEvent::Packet) => {
                        if !login_complete && session.identity().is_some() {
                            login_complete = true;
                            phase_deadline = Deadline::now() + Duration::from_secs(30);
                        }
                        if registration.is_none()
                            && let Some(identity) = session.identity()
                            && let Some(uuid) = identity.uuid
                        {
                            // The rule goes in with the record, so no tab list or
                            // count ever shows a hidden player, not even briefly.
                            let visible_to = snapshot
                                .extensions
                                .players()
                                .visibility(&uuid, &current_backend);
                            // Only a capped cluster asks whether the player may
                            // pass the cap.
                            let bypass_cap = snapshot.players.max_players().is_some() && {
                                use rift::config::AccessSubject;
                                snapshot
                                    .subject(Some(Uuid::from_bytes(uuid)))
                                    .holds(rift::players::MAX_PLAYERS_BYPASS)
                            };
                            // Ready at once on a single Rift; a cluster waits
                            // for the claim's commit.
                            let registered = if let Some(reservation) = name_reservation.take() {
                                reservation
                                    .claim_player(uuid, &current_backend, visible_to, bypass_cap)
                                    .await
                            } else {
                                snapshot
                                    .players
                                    .claim_player(
                                        uuid,
                                        &identity.name,
                                        &current_backend,
                                        visible_to,
                                        event.id(),
                                        bypass_cap,
                                    )
                                    .await
                            };
                            match registered {
                                Ok(guard) => {
                                    // Skins for other players' network tab lists.
                                    if let Some(profile) = session.authenticated_profile() {
                                        guard.set_properties(&profile.properties);
                                    }
                                    // For other peers' BungeeCord `IPOther`.
                                    guard.set_address(peer);
                                    registration = Some(guard);
                                }
                                Err(error) => {
                                    // A full or cut-off network says so; anything
                                    // else is told as it always was.
                                    let reason = match error.kind() {
                                        io::ErrorKind::QuotaExceeded
                                        | io::ErrorKind::NotConnected
                                        | io::ErrorKind::TimedOut => rift::text::reason(&error),
                                        _ => catalog::notice(Notice::LoginAlreadyConnected),
                                    };
                                    let _ =
                                        timeout(HANDSHAKE_TIMEOUT, session.disconnect_text(&reason))
                                            .await;
                                    return Err(error);
                                }
                            }
                        }
                        let ready = session.client.state.settled(rift::protocol::State::Play)
                            && (!network_enabled || session.can_switch())
                            && !session.switch_in_progress();
                        if ready {
                            event.retain_managed_backend(&current_backend);
                            if let Some(player) = &mut player {
                                if registered_backend != current_backend {
                                    player.move_backend(current_backend.clone());
                                    control.moved(event.id(), &current_backend);
                                    metrics.transfers.inc();
                                }
                            } else {
                                player = Some(Player::new_on_backend(
                                    metrics.clone(),
                                    current_backend.clone(),
                                ));
                                metrics.observe_login(event.elapsed());
                                let (guard, receiver) = control.register(
                                    event.id(),
                                    current_backend.clone(),
                                    session.handshake.protocol,
                                    session.player_name().unwrap_or_default().to_owned(),
                                    peer,
                                );
                                admin_registration = Some(guard);
                                transfers = Some(receiver);
                                if let Some(identity) = session.identity()
                                    && let Some(uuid) = identity.uuid
                                {
                                    let profile = rift::extensions::Profile {
                                        ip: peer.ip().to_canonical().to_string(),
                                        properties: session
                                            .authenticated_profile()
                                            .map(|profile| {
                                                profile
                                                    .properties
                                                    .iter()
                                                    .map(|property| {
                                                        rift::plugins::api::ProfileProperty {
                                                            name: property.name.clone(),
                                                            value: property.value.clone(),
                                                            signature: property.signature.clone(),
                                                        }
                                                    })
                                                    .collect()
                                            })
                                            .unwrap_or_default(),
                                    };
                                    let (handle, receiver) =
                                        snapshot.extensions.players().register_with(
                                            event.id(),
                                            &uuid,
                                            &identity.name,
                                            session.handshake.protocol,
                                            &current_backend,
                                            profile,
                                        );
                                    // 1.20.2+ clients said it during configuration.
                                    handle.set_locale(session.locale());
                                    published_locale = session.locale().map(str::to_owned);
                                    let language = handle.language();
                                    rift::text::catalog::set_language(language.as_deref());
                                    if let Some(extension) = &mut session.extension {
                                        extension.context.language = language;
                                    }
                                    directory = Some(handle);
                                    actions = Some(receiver);
                                    // Joining set the proxy contexts to `server` alone.
                                    session.sync_permission_contexts();
                                }
                            }
                            if registered_backend != current_backend {
                                // The directory first: it resolves the rule for the
                                // new server onto the roster record before the
                                // roster moves the player there.
                                if let Some(directory) = &directory {
                                    directory.set_server(&current_backend);
                                    // The switch reset them after the new Join Game.
                                    session.sync_permission_contexts();
                                }
                                if let Some(registration) = &registration {
                                    registration.set_server(&current_backend);
                                }
                                registered_backend.clone_from(&current_backend);
                                if let Some(extension) = &mut session.extension {
                                    extension.ready(&current_backend).await;
                                }
                            }
                            if let Some(reply) = transfer_reply.take() {
                                let _ = reply.send(Ok(serde_json::json!({
                                    "connection_id": event.id(), "backend": current_backend,
                                })));
                            }
                            if let Some(notice) = kick_notice.take() {
                                timeout(HANDSHAKE_TIMEOUT, session.send_text(&notice)).await??;
                            }
                        }
                        if playing && !ready {
                            phase_deadline = Deadline::now() + Duration::from_secs(30);
                        }
                        // Client Information arrives after Join Game on older
                        // clients and again whenever the language setting changes.
                        let languages = snapshot.extensions.players().language_generation();
                        if let Some(directory) = &directory
                            && (session.locale() != published_locale.as_deref()
                                || languages != language_generation)
                        {
                            directory.set_locale(session.locale());
                            published_locale = session.locale().map(str::to_owned);
                            language_generation = languages;
                            // A plugin's choice first, else the client's locale.
                            let language = directory.language();
                            rift::text::catalog::set_language(language.as_deref());
                            if let Some(extension) = &mut session.extension {
                                extension.context.language = language;
                            }
                        }
                    }
                    Ok(SessionEvent::BungeeCord(request)) => {
                        let live_snapshot = snapshot.latest();
                        if let Some(identity) = session.identity()
                            && let Ok(Some(payload)) = crate::bungee_runtime::handle(
                                &live_snapshot,
                                &current_backend,
                                &identity,
                                peer,
                                request,
                            )
                        {
                            timeout(HANDSHAKE_TIMEOUT, session.send_bungeecord(&payload)).await??;
                        }
                    }
                    Ok(SessionEvent::Suggestions(request)) => {
                        let live_snapshot = snapshot.latest();
                        let network = Network {
                            snapshot: &live_snapshot,
                            addresses: &live_snapshot.addresses,
                            metrics: &metrics,
                        };
                        timeout(
                            HANDSHAKE_TIMEOUT,
                            network.answer_suggestions(&mut session, &current_backend, &request),
                        )
                        .await??;
                    }
                    Ok(SessionEvent::ProxyCommand(command))
                        if permission_command(&session, &command).is_some() =>
                    {
                        let live_snapshot = snapshot.latest();
                        let args = permission_command(&session, &command).unwrap_or_default();
                        let output = match session.identity().and_then(|identity| identity.uuid) {
                            Some(uuid) => {
                                let sender = rift::permissions::command::Sender::Player(
                                    rift_permissions::Uuid::from_bytes(uuid),
                                );
                                rift::permissions::command::execute(
                                    &live_snapshot.perms.env(),
                                    &sender,
                                    &args,
                                )
                                .await
                            }
                            None => continue,
                        };
                        timeout(
                            HANDSHAKE_TIMEOUT,
                            session.send_system_component(&output.component()),
                        )
                        .await??;
                    }
                    Ok(SessionEvent::ProxyCommand(command)) => {
                        let live_snapshot = snapshot.latest();
                        let network = Network {
                            snapshot: &live_snapshot,
                            addresses: &live_snapshot.addresses,
                            metrics: &metrics,
                        };
                        let result = match timeout(
                            live_snapshot.config.limits.connect_timeout
                                + HANDSHAKE_TIMEOUT
                                + live_snapshot
                                    .config
                                    .managed_servers
                                    .values()
                                    .map(|server| server.start_timeout)
                                    .sum::<Duration>(),
                            network.command(&mut session, &current_backend, &command, event),
                        )
                        .await
                        {
                            Ok(result) => result,
                            Err(error) => Err(error.into()),
                        };
                        if let Some(target) =
                            settle_switch(&network, &mut session, &current_backend, result, event)
                                .await?
                        {
                            current_address =
                                live_snapshot.config.backends[&target].address().to_owned();
                            current_backend = target;
                            phase_deadline = Deadline::now() + Duration::from_secs(30);
                        }
                    }
                    Ok(SessionEvent::Dialog(click)) => {
                        let live_snapshot = snapshot.latest();
                        let network = Network {
                            snapshot: &live_snapshot,
                            addresses: &live_snapshot.addresses,
                            metrics: &metrics,
                        };
                        network
                            .dialog(&session, &current_backend, event, click)
                            .await;
                    }
                    Ok(SessionEvent::Menu(delivery)) => {
                        let live_snapshot = snapshot.latest();
                        let network = Network {
                            snapshot: &live_snapshot,
                            addresses: &live_snapshot.addresses,
                            metrics: &metrics,
                        };
                        network
                            .menu(&session, &current_backend, event, delivery)
                            .await;
                    }
                    Ok(SessionEvent::Chat(chat)) => {
                        let live_snapshot = snapshot.latest();
                        let network = Network {
                            snapshot: &live_snapshot,
                            addresses: &live_snapshot.addresses,
                            metrics: &metrics,
                        };
                        network.chat(&mut session, chat).await?;
                    }
                    Ok(SessionEvent::Disconnected) => break,
                    Ok(SessionEvent::BackendKicked(reason)) => {
                        let live_snapshot = snapshot.latest();
                        let network = Network {
                            snapshot: &live_snapshot,
                            addresses: &live_snapshot.addresses,
                            metrics: &metrics,
                        };
                        let Some((target, notice)) = network
                            .kicked(&mut session, &current_backend, &reason, event)
                            .await?
                        else {
                            break;
                        };
                        metrics.fallbacks.inc();
                        current_address = live_snapshot.config.backends[&target].address().to_owned();
                        current_backend = target;
                        kick_notice = Some(notice);
                        phase_deadline = Deadline::now() + Duration::from_secs(30);
                    }
                    Ok(SessionEvent::ClientClosed) => {
                        client_closed = true;
                        phase_deadline = Deadline::now() + Duration::from_secs(30);
                    }
                    Ok(SessionEvent::BackendClosed | SessionEvent::BackendFailed) => {
                        let live_snapshot = snapshot.latest();
                        let network = Network {
                            snapshot: &live_snapshot,
                            addresses: &live_snapshot.addresses,
                            metrics: &metrics,
                        };
                        if client_closed {
                            break;
                        }
                        if network_configured && !login_complete && session.reset_initial_backend() {
                            if let Some(extension) = &session.extension {
                                extension.release(&current_backend);
                            }
                            let next = candidates
                                .iter()
                                .position(|name| name == &current_backend)
                                .unwrap()
                                + 1;
                            if next < candidates.len()
                                && let Ok(target) = network
                                    .connect_initial(
                                        &mut session,
                                        &candidates[next..],
                                        &mut deadline,
                                        event,
                                    )
                                    .await
                            {
                                metrics.fallbacks.inc();
                                current_address =
                                    live_snapshot.config.backends[&target].address().to_owned();
                                current_backend = target;
                                phase_deadline = entry_deadline(&current_backend, deadline);
                                continue;
                            }
                        }
                        let candidates = network.recovery_candidates(&current_backend);
                        if network_enabled && session.can_switch() && !candidates.is_empty() {
                            match network
                                .switch(&mut session, &current_backend, &candidates, event)
                                .await
                            {
                                Ok(target) => {
                                    metrics.fallbacks.inc();
                                    current_address =
                                        live_snapshot.config.backends[&target].address().to_owned();
                                    current_backend = target;
                                    phase_deadline = Deadline::now() + Duration::from_secs(30);
                                    continue;
                                }
                                Err(error) => {
                                    let reason = if error.kind() == io::ErrorKind::PermissionDenied {
                                        rift::text::reason(&error)
                                    } else {
                                        catalog::notice(Notice::ConnectionLostNoFallback)
                                    };
                                    let _ =
                                        timeout(HANDSHAKE_TIMEOUT, session.disconnect_text(&reason))
                                            .await;
                                    return Err(error);
                                }
                            }
                        }
                        timeout(
                            HANDSHAKE_TIMEOUT,
                            session.disconnect_text(&catalog::notice(Notice::ConnectionLost)),
                        )
                        .await??;
                        break;
                    }
                    Err(error) => {
                        if let Some(reply) = transfer_reply.take() {
                            metrics.transfer_failures.inc();
                            let _ =
                                reply.send(Err(format!("transfer failed; session closed: {error}")));
                        }
                        let reason = if error.kind() == io::ErrorKind::Unsupported {
                            rift::text::reason(&error)
                        } else {
                            catalog::notice(Notice::ConnectionFailed)
                        };
                        let _ = timeout(HANDSHAKE_TIMEOUT, session.disconnect_text(&reason)).await;
                        return Err(error);
                    }
                }
            }
            Ok(())
        }
        .await;
        // Every menu shown ends with one close event, the last with the
        // session.
        session.end_menus();
        deliver_menu_events(&snapshot, &metrics, &mut session, &current_backend, event).await;
        ended?;
        drop(admin_registration);
        drop(directory);
        if let Some(reply) = transfer_reply {
            metrics.transfer_failures.inc();
            let _ = reply.send(Err("player disconnected during transfer".into()));
        }
        drop(registration);
    }
    Ok((session.client.io.sent, session.client.io.received))
}

/// Deliver the ends of menus `session` holds to whoever showed the menus.
async fn deliver_menu_events<C: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin>(
    snapshot: &Arc<Snapshot>,
    metrics: &Metrics,
    session: &mut Session<C, TcpStream>,
    current_backend: &str,
    event: &Connection,
) {
    let events = session.take_menu_events();
    if events.is_empty() {
        return;
    }
    let live_snapshot = snapshot.latest();
    let network = Network {
        snapshot: &live_snapshot,
        addresses: &live_snapshot.addresses,
        metrics,
    };
    for delivery in events {
        network
            .menu(session, current_backend, event, delivery)
            .await;
    }
}

/// Settle a player-initiated switch. If the old backend was lost while a target
/// was being preflighted, recover to an allowed hub; close an unusable session.
async fn settle_switch<C: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin>(
    network: &Network<'_>,
    session: &mut Session<C, TcpStream>,
    current_backend: &str,
    mut result: io::Result<Option<String>>,
    event: &mut Connection,
) -> io::Result<Option<String>> {
    if result.is_err()
        && let Some(extension) = &mut session.extension
    {
        extension.transfer_failed().await;
    }
    // A failed target must not strand that player without recovery.
    if result
        .as_ref()
        .is_err_and(|error| error.kind() != io::ErrorKind::PermissionDenied)
        && session.backend().is_none()
        && session.can_switch()
    {
        result = network
            .switch(
                session,
                current_backend,
                &network.recovery_candidates(current_backend),
                event,
            )
            .await
            .map(Some);
        if result.is_ok() {
            network.metrics.fallbacks.inc();
        }
    }
    if result.is_err() {
        let _ = timeout(
            HANDSHAKE_TIMEOUT,
            session.disconnect_text(&catalog::notice(Notice::SwitchIncomplete)),
        )
        .await;
    }
    result
}

pub(crate) async fn accept(
    listener: TcpListener,
    name: String,
    current: watch::Receiver<Arc<Snapshot>>,
    mut stop: watch::Receiver<bool>,
    metrics: Arc<Metrics>,
    admission: Arc<Mutex<Admission>>,
) {
    let mut sessions = JoinSet::new();
    loop {
        tokio::select! {
            biased;
            _ = stop.changed() => break,
            result = sessions.join_next(), if !sessions.is_empty() => {
                // A join error is a session that panicked or was aborted.
                if let Some(Err(error)) = result { log_error!("connection task: {error}"); }
            }
            accepted = listener.accept() => {
                let (client, peer) = match accepted {
                    Ok(connection) => connection,
                    Err(error) => {
                        log_warn!("accept: {error}");
                        sleep(Duration::from_millis(100)).await;
                        continue;
                    }
                };
                log_debug!("connection from {peer} on listener {name}");
                let mut event = Connection::new(&name, peer);
                metrics.accepted.inc();
                let snapshot = current.borrow().clone();
                let proxied = snapshot
                    .config
                    .proxy_protocol
                    .as_ref()
                    .is_some_and(|proxy| proxy.applies_to(&name));
                if proxied {
                    if !snapshot.config.proxy_protocol.as_ref().unwrap().trusts(peer.ip()) {
                        metrics.proxy_rejected.inc();
                        event.reject("proxy_untrusted", "connection did not come from a trusted PROXY protocol source");
                        continue;
                    }
                } else if !admission.lock().unwrap().allow(peer.ip(), snapshot.config.rate_limit, Instant::now()) {
                    metrics.rate_rejected.inc();
                    event.reject("rate_limited", "connection rate limit exceeded");
                    continue;
                }
                // Behind PROXY protocol the address is known only once the
                // header is read; `proxied_client` claims the slot then.
                let mut address_slot = None;
                if !proxied {
                    address_slot = AddressSlot::claim(&admission, peer.ip(), snapshot.config.limits.max_connections_per_address);
                    if address_slot.is_none() {
                        metrics.capacity_rejected.inc();
                        event.reject("address_capacity_exhausted", "too many open connections from this address");
                        continue;
                    }
                }
                let Some(active) = Active::new(metrics.clone(), snapshot.config.limits.max_connections) else {
                    metrics.capacity_rejected.inc();
                    event.reject("capacity_exhausted", "connection capacity exhausted");
                    continue;
                };
                let name = name.clone();
                let addresses = snapshot.addresses.clone();
                let metrics = metrics.clone();
                let admission = admission.clone();
                sessions.spawn(async move {
                    let mut client = client;
                    let result = if proxied {
                        proxied_client(&mut client, &snapshot, &metrics, &admission, &mut event, &mut address_slot).await
                    } else {
                        Ok(true)
                    };
                    let result = match result {
                        // Notices on this task are in the player's language.
                        Ok(true) => rift::text::catalog::session(handle(&mut client, &name, snapshot, &addresses, metrics.clone(), &mut event)).await,
                        Ok(false) => Ok((0, 0)),
                        Err(error) => Err(error),
                    };
                    // Make capacity available before the peer can observe EOF and
                    // reconnect. The handler borrows the socket until it returns.
                    drop(active);
                    drop(address_slot);
                    drop(client);
                    if let Err(error) = result {
                        metrics.errors.inc();
                        event.failed(&error);
                    }
                });
            }
        }
    }
    // Close listening sockets immediately, then keep all accepted sessions alive.
    drop(listener);
    while sessions.join_next().await.is_some() {}
}

/// Read the PROXY header from a trusted load balancer, then apply the
/// connection rate limit to the client it reports. Returns `false` when the
/// connection was rejected.
async fn proxied_client(
    client: &mut TcpStream,
    snapshot: &Snapshot,
    metrics: &Metrics,
    admission: &Arc<Mutex<Admission>>,
    event: &mut Connection,
    address_slot: &mut Option<AddressSlot>,
) -> io::Result<bool> {
    event.stage = "proxy_header";
    event.failure = "proxy_header";
    let header = match timeout(HANDSHAKE_TIMEOUT, rift::proxy_protocol::read_header(client)).await {
        Ok(Ok(header)) => header,
        Ok(Err(error)) => {
            metrics.proxy_rejected.inc();
            return Err(error);
        }
        Err(_) => {
            metrics.proxy_rejected.inc();
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "PROXY protocol: header not received",
            ));
        }
    };
    // LOCAL and UNKNOWN headers describe the proxy's own connection.
    if let Some(source) = header {
        event.set_peer_addr(source);
    }
    let peer = event.peer_addr().ip().to_canonical();
    if !admission
        .lock()
        .unwrap()
        .allow(peer, snapshot.config.rate_limit, Instant::now())
    {
        metrics.rate_rejected.inc();
        event.reject("rate_limited", "connection rate limit exceeded");
        return Ok(false);
    }
    *address_slot = AddressSlot::claim(
        admission,
        peer,
        snapshot.config.limits.max_connections_per_address,
    );
    if address_slot.is_none() {
        metrics.capacity_rejected.inc();
        event.reject(
            "address_capacity_exhausted",
            "too many open connections from this address",
        );
        return Ok(false);
    }
    Ok(true)
}

/// How the pinging client reads text; an unknown protocol gets components
/// as written.
fn status_profile(handshake: &Handshake) -> Profile {
    ProtocolVersion::new(handshake.protocol).ok().into()
}

/// Instance logins (see [`rift::instance_login`]) when the bus listens and
/// some managed server or service group has a `messaging` block. The key is
/// `local/instance-key` beside the configuration file, or in the working
/// directory without one. Adding the first `messaging` block needs a
/// restart, like other messaging changes.
fn instance_logins(
    config: &Config,
    source: Option<&std::path::Path>,
) -> io::Result<Option<Arc<rift::instance_login::Logins>>> {
    let listening = config
        .messaging
        .as_ref()
        .is_some_and(|messaging| messaging.listen.is_some());
    let wanted = config
        .managed_servers
        .values()
        .chain(config.service_groups.values().map(|group| &group.server))
        .any(|server| server.messaging.is_some());
    if !listening || !wanted {
        return Ok(None);
    }
    let directory = source
        .and_then(std::path::Path::parent)
        .unwrap_or(std::path::Path::new("."));
    rift::instance_login::Logins::open(directory)
        .map(|logins| Some(Arc::new(logins)))
        .map_err(|error| {
            io::Error::new(
                error.kind(),
                format!(
                    "{}: {error}",
                    directory.join(rift::instance_login::KEY_FILE).display()
                ),
            )
        })
}

/// Every address instances may reach the bus at, the preferred one first:
/// on a cluster peer its own bus address (`bus_address` in cluster.toml, else
/// its advertise host with the listener's port; see [`peer_bus_address`]);
/// otherwise `messaging.advertise`, else the bound address with `127.0.0.1`
/// for an unspecified IP, which only local instances can use (`rift check`
/// warns about nodes then). A cluster adds its other peers here.
fn bus_addresses(config: &Config, bound: SocketAddr) -> Vec<String> {
    let messaging = config.messaging.as_ref().expect("listening");
    let address = peer_bus_address(bound)
        .map(|(address, _)| address)
        .or_else(|| messaging.advertise.clone())
        .unwrap_or_else(|| {
            let ip = if bound.ip().is_unspecified() {
                std::net::IpAddr::from([127, 0, 0, 1])
            } else {
                bound.ip()
            };
            SocketAddr::new(ip, bound.port()).to_string()
        });
    let mut addresses = vec![address];
    if let Some(cluster) = rift::cluster::global() {
        for other in rift::cluster::bus::other_addresses(cluster) {
            if !addresses.contains(&other) {
                addresses.push(other);
            }
        }
    }
    addresses
}

/// A cluster peer's own bus address, and whether its `cluster.toml` names
/// it (`bus_address`) rather than deriving it from `advertise`. `None` on a
/// single Rift, and when `advertise` is a wildcard address: the messaging
/// section is shared, so `messaging.advertise` cannot tell peers apart.
fn peer_bus_address(bound: SocketAddr) -> Option<(String, bool)> {
    let settings = rift::cluster::global()?.settings();
    let address = settings.bus_address(bound.port())?;
    Some((address, settings.bus_address.is_some()))
}

/// The name the messaging certificate is verified for:
/// `messaging.advertise_server_name`; else the host of a cluster peer's
/// `bus_address`; else the host of `messaging.advertise`; else the host a
/// cluster peer derived from its `advertise`; else `localhost`.
fn bus_server_name(config: &Config, bound: SocketAddr) -> String {
    let messaging = config.messaging.as_ref().expect("listening");
    let host = |address: &str| rift::cluster::settings::host_of(address).to_owned();
    let peer = peer_bus_address(bound);
    messaging
        .advertise_server_name
        .clone()
        .or_else(|| {
            peer.as_ref()
                .filter(|(_, named)| *named)
                .map(|(address, _)| host(address.as_str()))
        })
        .or_else(|| {
            messaging
                .advertise
                .as_deref()
                .filter(|advertise| advertise.contains(':'))
                .map(host)
        })
        .or_else(|| peer.as_ref().map(|(address, _)| host(address.as_str())))
        .unwrap_or_else(|| "localhost".to_owned())
}

/// Where bus clients reach this peer, as a cluster announces it: the
/// preferred address of [`bus_addresses`] and its certificate's name.
fn bus_address(config: &Config, bound: SocketAddr) -> rift::cluster::bus::BusAddress {
    rift::cluster::bus::BusAddress {
        address: bus_addresses(config, bound).remove(0),
        server_name: bus_server_name(config, bound),
    }
}

/// Where instances reach the bus; see [`bus_addresses`].
fn bus_for_instances(config: &Config, bound: SocketAddr) -> io::Result<rift::instance_login::Bus> {
    let messaging = config.messaging.as_ref().expect("listening");
    let mut addresses = bus_addresses(config, bound);
    let address = addresses.remove(0);
    let server_name = bus_server_name(config, bound);
    let path = messaging
        .certificate
        .as_ref()
        .expect("validated with listen");
    let certificate = std::fs::read_to_string(path).map_err(|error| {
        io::Error::new(
            error.kind(),
            format!("messaging.certificate ({}): {error}", path.display()),
        )
    })?;
    Ok(rift::instance_login::Bus {
        address,
        fallback_addresses: addresses,
        server_name,
        certificate,
    })
}

/// Make `next` visible to new connections, in-flight sessions and health checks.
async fn publish(
    snapshot: &mut Arc<Snapshot>,
    next: Arc<Snapshot>,
    current: &watch::Sender<Arc<Snapshot>>,
    health: &mut Option<JoinHandle<()>>,
    metrics: &Arc<Metrics>,
) {
    snapshot.health.retire();
    *snapshot = next;
    catalog::install(snapshot.config.text.clone());
    snapshot.extensions.update_destinations(&snapshot.config);
    *snapshot.live.lock().unwrap() = Arc::downgrade(snapshot);
    current.send_replace(snapshot.clone());
    if let Some(task) = health.take() {
        task.abort();
        let _ = task.await;
    }
    *health = health_worker(
        snapshot.clone(),
        snapshot.addresses.clone(),
        metrics.clone(),
    );
}

fn health_worker(
    snapshot: Arc<Snapshot>,
    addresses: Arc<Vec<SocketAddr>>,
    metrics: Arc<Metrics>,
) -> Option<JoinHandle<()>> {
    let settings = snapshot.config.health_check?;
    Some(tokio::spawn(async move {
        loop {
            let mut probes = JoinSet::new();
            for (name, backend) in &snapshot.config.backends {
                if probes.len() >= 16 {
                    let _ = probes.join_next().await;
                }
                let name = name.clone();
                let backend = backend.clone();
                let snapshot = snapshot.clone();
                let addresses = addresses.clone();
                let metrics = metrics.clone();
                probes.spawn(async move {
                    let success = matches!(
                        timeout(settings.timeout, backend.connect(&addresses)).await,
                        Ok(Ok(_))
                    );
                    snapshot.health.record(&name, success);
                    metrics.health_checks.inc();
                    if !success {
                        metrics.health_failures.inc();
                    }
                });
            }
            while probes.join_next().await.is_some() {}
            // Wait after completion: probes never overlap or queue missed ticks.
            sleep(settings.interval).await;
        }
    }))
}

/// The bus logins of changed node definitions, to apply when a reload
/// commits.
type NodeChange = Option<Vec<rift::messaging::quic::Identity>>;

/// Every accepted configuration follows the same transaction, regardless of
/// whether it came from a signal, the website, or an API client.
async fn reconfigure(
    operation: crate::control::Operation,
    actor: &str,
    app: &crate::web::App,
    snapshot: &Arc<Snapshot>,
    services: &crate::web::Services,
) -> Result<(Arc<Snapshot>, crate::web::Prepared, NodeChange), crate::control::Error> {
    use crate::control::{self, Error};
    let path = app
        .path
        .clone()
        .ok_or_else(|| Error::conflict("no configuration file selected"))?;
    let active = snapshot
        .source
        .clone()
        .ok_or_else(|| Error::conflict("no configuration source available"))?;
    let path_for_prepare = path.clone();
    let active_config = snapshot.config.clone();
    let actor = actor.to_owned();
    let candidate = tokio::task::spawn_blocking(move || {
        control::prepare_with_instances(
            &path_for_prepare,
            &active,
            operation,
            &active_config,
            &actor,
        )
    })
    .await
    .map_err(Error::invalid)??;
    control::live_compatible(&candidate.config, &snapshot.config)
        .and_then(|()| app.record_settings_compatible(&candidate.config))
        .map_err(Error::invalid)?;
    // Every token must be readable before anything changes. Removing a node
    // that still runs servers already failed validation above.
    let node_change = (candidate.config.nodes != snapshot.config.nodes)
        .then(|| {
            let logins = rift::node::identities(&candidate.config.nodes)?;
            snapshot.nodes.check(&logins)?;
            io::Result::Ok(logins)
        })
        .transpose()
        .map_err(Error::invalid)?;
    let prepared = services.prepare(&candidate.config).await?;
    let mut service_addresses = services.addresses(&candidate.config, &prepared)?;
    if let Some(address) = snapshot.service_addresses.get("admin") {
        service_addresses.insert("admin".into(), *address);
    }
    let addresses: Vec<_> = snapshot
        .listener_addresses
        .values()
        .chain(service_addresses.values())
        .copied()
        .collect();
    check_bound_loops(&candidate.config, &addresses)?;
    let mut next = Snapshot::new(candidate.config, Some(snapshot))?;
    next.revision = control::revision(&candidate.source);
    next.source = Some(Arc::from(candidate.source.as_str()));
    next.listener_addresses = snapshot.listener_addresses.clone();
    next.service_addresses = service_addresses;
    next.addresses = Arc::new(addresses);
    if candidate.save {
        tokio::task::spawn_blocking(move || {
            control::persist(&path, &candidate.source, &candidate.previous_disk)
        })
        .await
        .map_err(Error::invalid)??;
    }
    // A named server whose node or backend the configuration changed since
    // `rift admin move` follows the configuration again. In a cluster the
    // leader forgets the moves; the other peers follow its write.
    if next.config.moved_servers != snapshot.config.moved_servers
        && rift::cluster::leader::runs_here()
        && let Some(store) = snapshot.instance_store.clone()
    {
        for name in snapshot.config.moved_servers.keys() {
            if !next.config.moved_servers.contains_key(name) {
                log_info!(
                    "managed_servers.{name}: the configuration changed since rift admin move, so it decides the node again"
                );
            }
        }
        let applied = next.config.moved_servers.clone();
        if let Err(error) = blocking(move || store.retain_moved_servers(&applied)).await {
            log_warn!("forgetting the moves of named servers failed: {error}");
        }
    }
    Ok((Arc::new(next), prepared, node_change))
}

pub(crate) type InstanceResult = Result<(Arc<Snapshot>, serde_json::Value), crate::control::Error>;

/// Keep the transaction and its replies owned until completion, even after
/// shutdown starts or the requesting client disconnects.
struct InstanceChange {
    task: JoinHandle<InstanceResult>,
    reply: Option<tokio::sync::oneshot::Sender<crate::control::Reply>>,
    admin_reply: Option<admin::Reply>,
}

impl InstanceChange {
    fn respond(self, response: Result<serde_json::Value, crate::control::Error>) {
        if self.reply.is_none()
            && self.admin_reply.is_none()
            && let Err(error) = &response
        {
            log_error!("automatic scaling failed: {}", error.message);
        }
        if let Some(reply) = self.admin_reply {
            let _ = reply.send(
                response
                    .as_ref()
                    .cloned()
                    .map_err(|error| error.message.clone()),
            );
        }
        if let Some(reply) = self.reply {
            let _ = reply.send(response.map(|value| value.to_string()));
        }
    }
}

/// Serialized by the same control queue as configuration reloads. Build and
/// validate a complete candidate before changing process ownership or routing.
pub(crate) async fn change_instance(
    operation: crate::control::Operation,
    snapshot: &Arc<Snapshot>,
) -> InstanceResult {
    use crate::control::{Error, Operation};
    match operation {
        Operation::CreateInstance { group } => create_instance(group, snapshot).await,
        Operation::RemoveInstance { name } => remove_instance(name, snapshot).await,
        Operation::MoveInstance(commit) => move_instance(commit, snapshot).await,
        _ => Err(Error::invalid("expected an instance operation")),
    }
}

async fn create_instance(group: String, snapshot: &Arc<Snapshot>) -> InstanceResult {
    use crate::control::Error;
    let mut config = snapshot.config.clone();
    let definition = config.service_groups.get(&group).ok_or_else(|| Error {
        status: 404,
        message: format!("unknown service group {group:?}"),
    })?;
    if snapshot.control.group(&group).suspended {
        return Err(Error::conflict(
            "service group is stopped; start the group before creating instances",
        ));
    }
    if definition
        .scaling
        .as_ref()
        .is_some_and(|policy| config.instance_names(&group).len() >= policy.max_instances)
    {
        return Err(Error::conflict(
            "service group reached scaling.max_instances",
        ));
    }
    // Check out template folders that come from git and are not there yet;
    // nodes fetch them from this host's template storage.
    if let Some(template) = definition
        .template
        .as_ref()
        .and_then(|template| config.templates.get(template))
    {
        for (name, source) in config.template_sources_of(template) {
            rift::template_source::ensure(
                &config.template_storage,
                &config.software_cache,
                name,
                source,
            )
            .await
            .map_err(|error| Error {
                status: 502,
                message: format!("syncing template source {name} failed: {error}"),
            })?;
        }
    }
    if definition.nodes.is_some() {
        return create_remote_instance(group, config, snapshot).await;
    }
    // Fetch template software before reserving a port or name; cached jars
    // return immediately and concurrent creations share one download.
    if let Some(software) = definition
        .template
        .as_ref()
        .and_then(|template| config.templates.get(template))
        .and_then(|template| template.software.clone())
    {
        rift::software::ensure(&config.software_cache, &software)
            .await
            .map_err(|error| Error {
                status: 502,
                message: format!("downloading {} failed: {error}", software.key()),
            })?;
    }
    let definition = &config.service_groups[&group];
    let reserved = snapshot
        .instance_store
        .as_ref()
        .map(|store| store.reserved_ports())
        .transpose()?
        .unwrap_or_default();
    let reservation = reserve_port(&config, &snapshot.addresses, definition, &reserved)
        .ok_or_else(|| Error::conflict("service group port range is exhausted"))?;
    let port = reservation.local_addr()?.port();
    let name = next_instance_name(snapshot, &config, &group)?;
    config.add_instance(&group, &name, port)?;
    let next = instance_snapshot(config, snapshot)?;
    let (provisioning_config, provisioning_name) = (next.config.clone(), name.clone());
    let store = snapshot.instance_store.clone();
    let receipt = blocking(move || {
        let plan = rift::provisioning::plan(&provisioning_config, &provisioning_name)?;
        if let Some(store) = &store {
            store.begin_creation(&provisioning_config, &provisioning_name, &plan)?;
        }
        let result =
            rift::provisioning::provision_planned(&provisioning_config, &provisioning_name, &plan)
                .and_then(|receipt| {
                    if let Some(store) = &store {
                        store.commit_creation(&provisioning_name)?;
                    }
                    Ok(receipt)
                });
        if result.is_err()
            && let Some(store) = &store
            && let Err(cleanup) = store.abort_creation(&provisioning_name)
        {
            return Err(io::Error::other(format!(
                "creation failed: {}; recovery required: {cleanup}",
                result.unwrap_err()
            )));
        }
        result
    })
    .await?;
    // Release the port only once the instance can claim it.
    drop(reservation);
    if let Err(error) = next.managed.add(&next.config, &name) {
        let (provisioning_config, provisioning_name) = (next.config.clone(), name.clone());
        let store = snapshot.instance_store.clone();
        if let Err(cleanup_error) = blocking(move || match store {
            Some(store) => store.undo_registration(&provisioning_name),
            None => {
                rift::provisioning::rollback(&provisioning_config, &provisioning_name, &receipt)
            }
        })
        .await
        {
            return Err(Error::conflict(format!(
                "instance registration failed: {error}; provisioning rollback failed: {cleanup_error}"
            )));
        }
        return Err(error.into());
    }
    let instance = &next.config.instances[&name];
    let group = &next.config.service_groups[&instance.group];
    if group.scaling.is_some() && !group.server.autostart {
        // Start newly provisioned capacity immediately. The per-group
        // cooldown bounds provisioning, not process readiness.
        if let Err(error) = next.managed.request_scale_start(&name) {
            log_warn!("automatic start of {name} rejected: {error}");
        }
    }
    let response = serde_json::json!({
        "name": name,
        "group": instance.group,
        "port": instance.port,
        "address": next.config.backends[&name].address(),
        "template": group.template,
        "storage": group.storage.as_str(),
        "created": true,
    });
    Ok((Arc::new(next), response))
}

/// Software and templates are fetched by the agent; this host only places
/// the instance, records it and asks the node to prepare its directory.
async fn create_remote_instance(
    group: String,
    mut config: Config,
    snapshot: &Arc<Snapshot>,
) -> InstanceResult {
    use crate::control::Error;
    let node = crate::scaling::place(&config, &group, &snapshot.nodes, &snapshot.control)
        .map_err(Error::conflict)?;
    let definition = &config.service_groups[&group];
    let mut reserved = snapshot
        .instance_store
        .as_ref()
        .map(|store| store.reserved_ports_on(Some(&node)))
        .transpose()?
        .unwrap_or_default();
    reserved.extend(
        config
            .instances
            .values()
            .filter(|instance| instance.node.as_deref() == Some(node.as_str()))
            .map(|instance| instance.port),
    );
    let port = (definition.port_start..=definition.port_end)
        .find(|port| !reserved.contains(port))
        .ok_or_else(|| {
            Error::conflict(format!(
                "service group port range is exhausted on node {node}"
            ))
        })?;
    let name = next_instance_name(snapshot, &config, &group)?;
    config.add_instance_on(&group, &name, port, Some(&node))?;
    let next = instance_snapshot(config, snapshot)?;
    let mut prepare = rift::provisioning::remote_prepare(&next.config, &name)?;
    seal_forwarding_secret(&mut prepare, &next, &node)?;
    let plan = rift::provisioning::Plan {
        directory: prepare.directory.clone(),
        marker: None,
        stage: None,
        created: false,
    };
    let store = snapshot.instance_store.clone();
    if let Some(store) = &store {
        let (store, config, name, plan) = (store.clone(), next.config.clone(), name.clone(), plan);
        blocking(move || store.begin_creation(&config, &name, &plan)).await?;
    }
    let abort = |store: Option<Arc<rift::instance_store::Store>>, name: String| async move {
        if let Some(store) = store {
            let _ = blocking(move || store.abort_creation(&name)).await;
        }
    };
    // Software downloads on the node can take as long as they do locally.
    let prepared = snapshot
        .nodes
        .request(
            &node,
            &rift::node::protocol::Command::Prepare(Box::new(prepare.clone())),
            admin::DOWNLOAD_DEADLINE,
        )
        .await;
    let prepared = match prepared {
        Ok(prepared) => prepared,
        Err(error) => {
            abort(store, name.clone()).await;
            return Err(Error {
                status: 502,
                message: format!("node {node} could not prepare {name}: {error}"),
            });
        }
    };
    let committed = match &store {
        Some(store) => {
            let (store, name) = (store.clone(), name.clone());
            blocking(move || store.commit_creation(&name)).await
        }
        None => Ok(()),
    };
    let registered = committed.and_then(|()| next.managed.add(&next.config, &name));
    if let Err(error) = registered {
        if let Some(store) = &store {
            let (store, name) = (store.clone(), name.clone());
            let _ = blocking(move || {
                store
                    .undo_registration(&name)
                    .or_else(|_| store.abort_creation(&name))
            })
            .await;
        }
        if prepared["created"] == true {
            let _ = snapshot
                .nodes
                .request(
                    &node,
                    &rift::node::protocol::Command::Remove {
                        server: name.clone(),
                        directory: prepare.directory.clone(),
                        storage: prepare.storage,
                    },
                    Duration::from_secs(60),
                )
                .await;
        }
        return Err(error.into());
    }
    let instance = &next.config.instances[&name];
    let group = &next.config.service_groups[&instance.group];
    if group.scaling.is_some()
        && !group.server.autostart
        && let Err(error) = next.managed.request_scale_start(&name)
    {
        log_warn!("automatic start of {name} rejected: {error}");
    }
    let response = serde_json::json!({
        "name": name,
        "group": instance.group,
        "port": instance.port,
        "address": next.config.backends[&name].address(),
        "node": node,
        "template": group.template,
        "storage": group.storage.as_str(),
        "created": true,
    });
    Ok((Arc::new(next), response))
}

async fn remove_instance(name: String, snapshot: &Arc<Snapshot>) -> InstanceResult {
    use crate::control::Error;
    let mut config = snapshot.config.clone();
    let Some(instance) = config.instances.remove(&name) else {
        return Err(Error {
            status: 404,
            message: format!("unknown service instance {name:?}"),
        });
    };
    if let Some(node) = instance.node.clone() {
        return remove_remote_instance(name, node, instance, config, snapshot).await;
    }
    config.backends.remove(&name);
    config.managed_servers.remove(&name);
    config.draining.remove(&name);
    config.validate().map_err(|error| {
        Error::conflict(format!("instance is referenced by configuration: {error}"))
    })?;
    let next = instance_snapshot(config, snapshot)?;
    let (provisioning_config, provisioning_name) = (snapshot.config.clone(), name.clone());
    blocking(move || rift::provisioning::validate_remove(&provisioning_config, &provisioning_name))
        .await
        .map_err(Error::conflict)?;
    next.managed.remove(&name).await.map_err(Error::conflict)?;
    let storage = instance.storage;
    let (provisioning_config, provisioning_name) = (snapshot.config.clone(), name.clone());
    // Process ownership has ended. Publish deregistration even if a filesystem
    // error leaves files behind, and make that cleanup failure visible.
    let store = snapshot.instance_store.clone();
    let cleanup_error = blocking(move || match store {
        Some(store) => store.finish_removal(&provisioning_name),
        None => rift::provisioning::remove(&provisioning_config, &provisioning_name),
    })
    .await
    .err()
    .map(|error| error.to_string());
    let files_removed = storage.discards_data() && cleanup_error.is_none();
    let response = serde_json::json!({
        "name": name,
        "removed": true,
        "storage": storage.as_str(),
        "files_removed": files_removed,
        "cleanup_error": cleanup_error,
    });
    Ok((Arc::new(next), response))
}

/// Stop the process through its agent, then delete disposable files there. An
/// unreachable node cleans up on reconnection, when it reconciles its list.
async fn remove_remote_instance(
    name: String,
    node: String,
    instance: rift::config::ServiceInstance,
    mut config: Config,
    snapshot: &Arc<Snapshot>,
) -> InstanceResult {
    use crate::control::Error;
    let directory = snapshot.config.managed_servers[&name].directory.clone();
    config.backends.remove(&name);
    config.managed_servers.remove(&name);
    config.draining.remove(&name);
    config.validate().map_err(|error| {
        Error::conflict(format!("instance is referenced by configuration: {error}"))
    })?;
    let next = instance_snapshot(config, snapshot)?;
    next.managed.remove(&name).await.map_err(Error::conflict)?;
    let cleanup_error = snapshot
        .nodes
        .request(
            &node,
            &rift::node::protocol::Command::Remove {
                server: name.clone(),
                directory,
                storage: instance.storage,
            },
            Duration::from_secs(60),
        )
        .await
        .err()
        .map(|error| error.to_string());
    if let Some(store) = snapshot.instance_store.clone() {
        let name = name.clone();
        blocking(move || store.finish_removal(&name)).await?;
    }
    let files_removed = instance.storage.discards_data() && cleanup_error.is_none();
    let response = serde_json::json!({
        "name": name,
        "node": node,
        "removed": true,
        "storage": instance.storage.as_str(),
        "files_removed": files_removed,
        "cleanup_error": cleanup_error,
    });
    Ok((Arc::new(next), response))
}

/// Commit a move that `crate::moving::run` prepared: the instance is parked
/// and, unless `--no-copy`, its folder is staged on the new node. Until the
/// database records the new node, every failure puts things back as they
/// were; afterwards only cleanup is left, and its failures are reported.
async fn move_instance(commit: crate::moving::Commit, snapshot: &Arc<Snapshot>) -> InstanceResult {
    use crate::control::Error;
    use rift::node::{protocol, transfer};
    let crate::moving::Commit {
        instance: name,
        from,
        to,
        copy,
        keep_source,
    } = commit;
    // The copy is done; the old node only needs to be reachable to delete
    // the old folder, which may also fail later.
    let checked = crate::moving::check(snapshot, &name, &to, false).map_err(Error::conflict)?;
    if checked.from != from {
        return Err(Error::conflict(format!(
            "{name} moved to node {} meanwhile",
            checked.from
        )));
    }
    if !snapshot.managed.is_moving(&name) {
        return Err(Error::conflict(format!(
            "{name} is not stopped for a move; use rift admin move"
        )));
    }
    let (directory, named) = (checked.directory, checked.named);
    let automatic = snapshot
        .managed
        .snapshot()
        .into_iter()
        .find(|server| server.name == name)
        .is_none_or(|server| server.automatic_enabled);
    let mut config = snapshot.config.clone();
    if named {
        // A named server keeps its port, which `check` found free.
        config.move_named_server(&name, &to)?;
    } else {
        let port = move_port(snapshot, &name, &to)?;
        config.move_instance(&name, &to, port)?;
    }
    let next = instance_snapshot(config, snapshot)?;
    let nodes = &snapshot.nodes;
    let unreachable = |message: String| Error {
        status: 502,
        message,
    };
    if copy {
        transfer::commit(nodes, &name, &to, &directory)
            .await
            .map_err(|error| {
                unreachable(format!(
                    "node {to} could not put the folder of {name} in place: {error}"
                ))
            })?;
    } else {
        let listing = protocol::Command::Files(protocol::Files {
            server: name.clone(),
            directory: directory.clone(),
            method: "GET".into(),
            path: String::new(),
            folder: false,
            content: None,
            offset: None,
        });
        match nodes.request(&to, &listing, Duration::from_secs(15)).await {
            Ok(_) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                return Err(Error::conflict(format!(
                    "node {to} has no folder {}; restore the folder of {name} there first, or move without --no-copy",
                    directory.display()
                )));
            }
            Err(error) => {
                return Err(unreachable(format!(
                    "node {to} could not check the folder of {name}: {error}"
                )));
            }
        }
    }
    // A folder that is in place but not recorded is taken back again, kept
    // for the next attempt where the node can resume a copy.
    let undo = || async {
        if copy {
            transfer::set_aside(nodes, &name, &to, &directory).await;
        }
    };
    // The folder keeps its world; only its port and address change. Named
    // servers are never provisioned: they keep their port and files.
    let prepared = if named {
        Ok(serde_json::Value::Null)
    } else {
        match rift::provisioning::remote_prepare(&next.config, &name) {
            Ok(prepare) => {
                nodes
                    .request(
                        &to,
                        &protocol::Command::Prepare(Box::new(prepare)),
                        Duration::from_secs(120),
                    )
                    .await
            }
            Err(error) => Err(error),
        }
    };
    match prepared {
        Ok(result) if result["created"] != true => {}
        Ok(_) => {
            return Err(Error::conflict(format!(
                "the folder of {name} disappeared from node {to} during the move"
            )));
        }
        Err(error) => {
            undo().await;
            return Err(unreachable(format!(
                "node {to} could not update the port of {name}: {error}"
            )));
        }
    }
    if let Err(error) = snapshot.managed.retire_moved(&name).await {
        undo().await;
        return Err(Error::conflict(format!(
            "the old worker of {name} could not be retired: {error}"
        )));
    }
    let record = |config: Config, from: String| {
        let (store, name) = (snapshot.instance_store.clone(), name.clone());
        async move {
            match store {
                Some(store) if named => {
                    blocking(move || store.set_moved_server(&name, config.moved_servers.get(&name)))
                        .await
                }
                Some(store) => blocking(move || store.move_instance(&config, &name, &from)).await,
                // `check` refuses to move a named server without a database.
                None => Ok(()),
            }
        }
    };
    let registered = match record(next.config.clone(), from.clone()).await {
        Ok(()) => next
            .managed
            .add_moved(&next.config, &name, automatic)
            .map_err(|error| {
                (
                    true,
                    format!("{name} could not be registered on node {to}: {error}"),
                )
            }),
        Err(error) => Err((false, error.to_string())),
    };
    if let Err((recorded, message)) = registered {
        // Back to the old node, as if the move never started.
        let reverted = match recorded {
            true => record(snapshot.config.clone(), to.clone()).await,
            false => Ok(()),
        };
        let restored = snapshot
            .managed
            .add_moved(&snapshot.config, &name, automatic);
        undo().await;
        return Err(match reverted.and(restored) {
            Ok(()) => Error::conflict(message),
            Err(error) => Error::conflict(format!(
                "{message}; restoring {name} on node {from} failed too, restart the proxy: {error}"
            )),
        });
    }
    // Recorded: from here on, failures are only reported.
    let mut cleanup = Vec::new();
    if copy && let Err(error) = transfer::finish(nodes, &name, &to, &directory).await {
        cleanup.push(format!(
            "the move marker in the folder on node {to} was not removed: {error}"
        ));
    }
    let mut source_removed = false;
    // Like every node deletion, only a folder named after its server; a
    // named server may live in any folder.
    let deletable = directory.file_name() == Some(std::ffi::OsStr::new(&name));
    if copy && !keep_source && !deletable {
        cleanup.push(format!(
            "the old folder {} on node {from} was kept, since it is not named after {name}; delete it yourself",
            directory.display()
        ));
    }
    if copy && !keep_source && deletable {
        let discard = protocol::Command::Discard {
            server: name.clone(),
            directory: directory.clone(),
        };
        match nodes
            .request(&from, &discard, Duration::from_secs(300))
            .await
        {
            Ok(result) => source_removed = result["removed"] == true,
            Err(error) => cleanup.push(format!(
                "the old folder on node {from} was not deleted: {error}"
            )),
        }
    }
    let instance = next.config.instances.get(&name);
    let address = next.config.backends[&name].address();
    let port = address
        .rsplit_once(':')
        .and_then(|(_, port)| port.parse::<u16>().ok());
    // Where the Lua configuration still puts a named server, until edited.
    let configured_node = next
        .config
        .moved_servers
        .get(&name)
        .map(|moved| moved.configured_node.clone());
    if let Some(configured) = &configured_node {
        log_info!(
            "managed_servers.{name} stays on node {to} until its node and backend change in the configuration, which still names node {configured}; set them to {to} and {address} there"
        );
    }
    let response = serde_json::json!({
        "name": name,
        "moved": true,
        "group": instance.map(|instance| &instance.group),
        "from": from,
        "node": to,
        "port": port,
        "address": address,
        "storage": instance.map(|instance| instance.storage.as_str()),
        "configured_node": configured_node,
        "files_copied": copy,
        "source_removed": source_removed,
        "cleanup_error": (!cleanup.is_empty()).then(|| cleanup.join("; ")),
    });
    Ok((Arc::new(next), response))
}

/// The port `name` gets on node `to`: its current one if that is free there,
/// else the first free port of its group's range.
fn move_port(snapshot: &Snapshot, name: &str, to: &str) -> Result<u16, crate::control::Error> {
    let config = &snapshot.config;
    let instance = &config.instances[name];
    let group = &config.service_groups[&instance.group];
    let mut reserved = snapshot
        .instance_store
        .as_ref()
        .map(|store| store.reserved_ports_on(Some(to)))
        .transpose()?
        .unwrap_or_default();
    reserved.extend(
        config
            .instances
            .values()
            .filter(|instance| instance.node.as_deref() == Some(to))
            .map(|instance| instance.port),
    );
    // Named servers on that node listen on their backend's port.
    reserved.extend(
        config
            .managed_servers
            .iter()
            .filter(|(name, server)| {
                server.node.as_deref() == Some(to) && !config.instances.contains_key(*name)
            })
            .filter_map(|(name, _)| config.backends.get(name))
            .filter_map(|backend| backend.address().rsplit_once(':')?.1.parse::<u16>().ok()),
    );
    std::iter::once(instance.port)
        .chain(group.port_start..=group.port_end)
        .find(|port| !reserved.contains(port))
        .ok_or_else(|| {
            crate::control::Error::conflict(format!(
                "service group port range is exhausted on node {to}"
            ))
        })
}

/// Tell every (re)connected node which servers it still runs for this
/// controller; it stops and deletes the rest. Runs for the process lifetime.
async fn reconcile_nodes(current: watch::Receiver<Arc<Snapshot>>) {
    let nodes = current.borrow().nodes.clone();
    loop {
        for node in nodes.reconnected().await {
            let snapshot = current.borrow().clone();
            let servers = snapshot.managed.names_on(&node);
            let nodes = nodes.clone();
            tokio::spawn(async move {
                let command = rift::node::protocol::Command::Reconcile { servers };
                match nodes
                    .request(&node, &command, Duration::from_secs(120))
                    .await
                {
                    Ok(result) => {
                        let changed = result["stopped"].as_array().is_some_and(|v| !v.is_empty())
                            || result["removed"].as_array().is_some_and(|v| !v.is_empty());
                        if changed {
                            log_info!("node {node} reconciled: {result}");
                        }
                    }
                    Err(error) => log_error!("node {node} reconciliation failed: {error}"),
                }
            });
        }
    }
}

/// Plugin starts, stops, restarts, reloads and failures in the operator
/// audit log: Rift itself (`system`) or the operator who asked for a restart.
/// Only the event and the plugin name are recorded, never error text.
async fn audit_plugins(
    mut lifecycle: tokio::sync::broadcast::Receiver<rift::plugins::monitor::Lifecycle>,
    workflows: Arc<crate::operator::Store>,
) {
    use tokio::sync::broadcast::error::RecvError;
    loop {
        match lifecycle.recv().await {
            Ok(change) => {
                let outcome = if matches!(change.event.as_str(), "failed" | "reload_failed") {
                    "failed"
                } else {
                    "completed"
                };
                if let Err(error) = workflows
                    .audit_async(
                        change.actor.as_deref().unwrap_or("system"),
                        &format!("plugin {}", change.event),
                        &change.plugin,
                        outcome,
                        0,
                    )
                    .await
                {
                    log_error!("plugin lifecycle audit failed: {error}");
                }
            }
            Err(RecvError::Lagged(missed)) => {
                log_warn!("{missed} plugin lifecycle change(s) were not audited");
            }
            Err(RecvError::Closed) => return,
        }
    }
}

/// Announce committed instance changes so plugins can follow capacity, like
/// CloudNet's service lifecycle events.
fn instance_event(snapshot: &Snapshot, response: &serde_json::Value) {
    let mut event = response.clone();
    event["event"] = serde_json::json!(if response["created"] == true {
        "created"
    } else if response["moved"] == true {
        "moved"
    } else {
        "removed"
    });
    crate::messaging_runtime::emit(&snapshot.messaging, "rift.events.instances", event);
}

/// Run filesystem provisioning work off the async runtime. A leader task's
/// term goes along, so the writes it makes there carry it too.
pub(crate) async fn blocking<T: Send + 'static>(
    work: impl FnOnce() -> io::Result<T> + Send + 'static,
) -> io::Result<T> {
    let term = rift::cluster::leader::current_term();
    tokio::task::spawn_blocking(move || rift::cluster::leader::with_thread_term(term, work))
        .await
        .map_err(io::Error::other)?
}

/// Hand the node the forwarding secret its Paper instance needs, sealed with
/// the node's token, so operators need not copy it to every node.
fn seal_forwarding_secret(
    prepare: &mut rift::node::protocol::Prepare,
    snapshot: &Snapshot,
    node: &str,
) -> io::Result<()> {
    let (Some(_), Some(secret)) = (prepare.forwarding, &snapshot.forwarding_secret) else {
        return Ok(());
    };
    let settings = snapshot
        .config
        .nodes
        .get(node)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "unknown node"))?;
    // A cluster peer's embedded agent has the forwarding secret of its own
    // process, which every peer shares.
    if settings.peer {
        return Ok(());
    }
    let token = rift::node::token(node, &settings.token_env)?;
    prepare.forwarding_secret = Some(rift::node::seal::seal(&token, node, secret)?);
    Ok(())
}

/// Instance changes keep the active source, revision and bound sockets.
pub(crate) fn instance_snapshot(config: Config, snapshot: &Arc<Snapshot>) -> io::Result<Snapshot> {
    let mut next = Snapshot::new(config, Some(snapshot))?;
    next.source = snapshot.source.clone();
    next.revision = snapshot.revision.clone();
    next.listener_addresses = snapshot.listener_addresses.clone();
    next.service_addresses = snapshot.service_addresses.clone();
    next.addresses = snapshot.addresses.clone();
    Ok(next)
}

/// Hold the first free loopback port in the group's range. Ports configured
/// for other backends (including `localhost` aliases) or bound by Rift itself
/// are skipped; the listener keeps the port reserved during provisioning.
fn reserve_port(
    config: &Config,
    bound: &[SocketAddr],
    group: &rift::config::ServiceGroup,
    reserved: &std::collections::BTreeSet<u16>,
) -> Option<std::net::TcpListener> {
    (group.port_start..=group.port_end).find_map(|port| {
        if reserved.contains(&port) {
            return None;
        }
        let address = SocketAddr::from(([127, 0, 0, 1], port));
        let configured = config.backends.values().any(|backend| {
            backend.check_loop(address).is_err()
                || backend
                    .address()
                    .rsplit_once(':')
                    .is_some_and(|(host, configured)| {
                        host.trim_end_matches('.').eq_ignore_ascii_case("localhost")
                            && configured.parse::<u16>().ok() == Some(port)
                    })
        });
        let listening = bound.iter().any(|bound| {
            bound.port() == port
                && (bound.ip().is_unspecified() || bound.ip().to_canonical() == address.ip())
        });
        if configured || listening {
            return None;
        }
        std::net::TcpListener::bind(address).ok()
    })
}

/// Sequence numbers grow durably, so a removed instance's
/// name is never reassigned to a different instance.
fn next_instance_name(
    snapshot: &Snapshot,
    config: &Config,
    group: &str,
) -> Result<String, crate::control::Error> {
    if let Some(store) = &snapshot.instance_store {
        return store
            .allocate_name(config, group)
            .map_err(crate::control::Error::from);
    }
    let mut sequences = snapshot.instance_sequence.lock().unwrap();
    let sequence = sequences.entry(group.to_owned()).or_default();
    loop {
        *sequence = sequence
            .checked_add(1)
            .ok_or_else(|| crate::control::Error::conflict("instance name sequence exhausted"))?;
        let name = format!("{group}-{sequence}");
        let case_conflict = config.network.bungeecord
            && config
                .backends
                .keys()
                .any(|backend| backend.eq_ignore_ascii_case(&name));
        if !config.is_destination(&name) && !case_conflict {
            return Ok(name);
        }
    }
}

/// The arguments of a `/perms` or `/rp` command the proxy answers itself,
/// unless an extension or plugin command of that name takes it.
fn permission_command<C, B>(
    session: &rift::session::Session<C, B>,
    command: &str,
) -> Option<Vec<String>>
where
    C: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin,
    B: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin,
{
    let mut words = rift::permissions::command::split(command);
    let root = words.first()?;
    if !rift::permissions::command::COMMAND_NAMES.contains(&root.as_str())
        || session
            .extension
            .as_ref()
            .is_some_and(|extension| extension.intercepts(root))
    {
        return None;
    }
    words.remove(0);
    Some(words)
}

pub async fn serve(config: Config, source: Option<PathBuf>) -> io::Result<()> {
    use crate::{control, web};
    // Install handlers before advertising readiness and resolve the selected
    // file once, so saving through a symlink updates its target atomically.
    let mut signals = Signals::new()?;
    let source = source.map(std::fs::canonicalize).transpose()?;
    let (config, document) = if let Some(path) = source.clone() {
        tokio::task::spawn_blocking(move || -> io::Result<_> {
            let text = control::read_source(&path)?;
            let config = Config::from_lua_at_unrestored(&text, &path)?;
            Ok((config, Some(text)))
        })
        .await
        .map_err(io::Error::other)??
    } else {
        (config, None)
    };
    // A cluster peer attached its replicated instance database before.
    let attached = rift::cluster::attach::attached_database();
    let cluster = rift::cluster::global().cloned();
    // Only a cluster's leader recovers and makes configuration-derived
    // writes, once it leads (see `crate::cluster_runtime::lead`).
    let recover = cluster.is_none();
    let persistent = source.is_some() || !config.service_groups.is_empty() || attached.is_some();
    let (config, instance_store, permissions, restored_ports) = blocking(move || {
        let mut config = config;
        if persistent {
            // One database, one owner: the instance registry and the
            // permission store share the connection. A standby waits here
            // until the owning Rift stops.
            let database = match attached {
                Some(database) => database,
                None => Arc::new(rift::database::Database::connect(
                    &config.database_location(),
                )?),
            };
            // The upgrade reads fields that validation rejects, so it runs
            // before anything validates the configuration.
            let permissions =
                rift::permissions::Authority::open(database.clone(), &config.permissions)?;
            if recover
                && let Some(applied) =
                    permissions.migrate_once(|| rift::extensions::upgrade_nodes(&config))?
                && applied.ops > 0
            {
                log_info!(
                    "copied {} permission changes from the extension store into revision {}",
                    applied.ops,
                    applied.revision
                );
            }
            let store = Arc::new(rift::instance_store::Store::new(database)?);
            store.restore_with(&mut config, recover)?;
            let ports = store.reserve_restored_ports(&config)?;
            Ok((config, Some(store), Arc::new(permissions), ports))
        } else {
            let permissions = rift::permissions::Authority::memory(&config.permissions);
            Ok((config, None, Arc::new(permissions), Vec::new()))
        }
    })
    .await?;
    // A cluster's leader sweeps (see `crate::cluster_runtime::lead`).
    let permission_sweeper = cluster.is_none().then(|| permissions.spawn_sweeper());
    let mut initial = Snapshot::first(config, permissions)?;
    if let Some(store) = instance_store {
        initial.managed.with_persistence(store.clone())?;
        // Group states and node schedules reach `control` only through the
        // store's apply hooks: now, and after every write to them.
        let (groups, nodes) = (initial.control.clone(), initial.control.clone());
        store.watch_states(
            move |states| groups.restore_groups(states),
            move |schedules| nodes.restore_nodes(schedules),
        )?;
        initial.instance_store = Some(store);
    }
    // A cluster coordinates its managed servers before their workers
    // launch: only the leader's act.
    let coordinated = match (&cluster, &initial.instance_store) {
        (Some(cluster), Some(store)) => {
            Some(crate::cluster_runtime::prepare(cluster, &initial, store)?)
        }
        _ => None,
    };
    if cluster.is_none() {
        initial.prune_groups();
        initial.prune_nodes();
    }
    let admin_secret = initial
        .config
        .admin
        .as_ref()
        .map(admin::token)
        .transpose()?;
    if let Some(document) = document {
        initial.revision = control::revision(&document);
        initial.source = Some(Arc::from(document));
    }
    let mut listeners = Vec::new();
    for (name, address) in &initial.config.listeners {
        let listener = TcpListener::bind(address).await.map_err(|error| {
            io::Error::new(
                error.kind(),
                format!("listeners.{name} ({address}): {error}"),
            )
        })?;
        initial
            .listener_addresses
            .insert(name.clone(), listener.local_addr()?);
        listeners.push((name.clone(), listener));
    }
    let admin_listener = match &initial.config.admin {
        Some(settings) => Some(TcpListener::bind(settings.listen).await.map_err(|error| {
            io::Error::new(
                error.kind(),
                format!(
                    "admin.listen ({}): {error}; choose an unused loopback port",
                    settings.listen
                ),
            )
        })?),
        None => None,
    };
    let mut services = web::Services::default();
    let prepared = services.prepare(&initial.config).await?;
    initial.service_addresses = services.addresses(&initial.config, &prepared)?;
    if let Some(listener) = &admin_listener {
        initial
            .service_addresses
            .insert("admin".into(), listener.local_addr()?);
    }
    let mut streams = crate::messaging_runtime::open_streams(&initial.config).await?;
    // The proxy declares the permission change log itself: file-backed
    // beside the instance database, in memory without a configuration file.
    let changes_directory = persistent.then(|| {
        initial
            .config
            .instance_database
            .with_extension("perms-changes")
    });
    let changes =
        rift::permissions::control::open_changes_stream(changes_directory.as_deref()).await?;
    initial.perms.set_changes_stream(changes.clone());
    streams.insert(rift_permissions::wire::CHANGES.to_owned(), changes);
    initial.messaging_streams = Arc::new(streams);
    let logins = instance_logins(&initial.config, source.as_deref())?;
    let messaging_server = crate::messaging_runtime::listen(&initial, logins.clone()).await?;
    if let (Some(logins), Some(server)) = (&logins, &messaging_server) {
        logins.set_bus(bus_for_instances(
            &initial.config,
            server.local_addr().map_err(io::Error::other)?,
        )?);
        initial
            .managed
            .set_logins(logins.clone(), &initial.config)?;
    }
    let message_handler =
        rift::message_script::MessageHandler::new(&initial.config, initial.messaging.clone())
            .map_err(io::Error::other)?
            .map(|handler| handler.with_players(initial.extensions.player_api()));
    let messaging_controls = crate::messaging_runtime::Controls::new(initial.messaging.clone())?;
    let player_requests = crate::messaging_runtime::PlayerRequests::new(initial.messaging.clone())?;
    let network_requests =
        crate::messaging_runtime::NetworkRequests::new(initial.messaging.clone())?;
    let server_states = crate::messaging_runtime::ServerStates::new(initial.messaging.clone())?;
    let permission_bus = initial.perms.listen()?;
    // This peer's players and bus join the cluster before any login.
    let mut peer = match (&cluster, coordinated) {
        (Some(cluster), Some(coordinated)) => {
            let bound = messaging_server
                .as_ref()
                .map(|server| server.local_addr().map_err(io::Error::other))
                .transpose()?;
            let address = bound.map(|bound| bus_address(&initial.config, bound));
            Some(
                crate::cluster_runtime::attach(
                    cluster,
                    coordinated,
                    &initial,
                    logins.clone(),
                    address,
                    messaging_server.is_some(),
                )
                .await?,
            )
        }
        _ => None,
    };
    initial.addresses = Arc::new(
        initial
            .listener_addresses
            .values()
            .chain(initial.service_addresses.values())
            .copied()
            .collect(),
    );
    check_bound_loops(&initial.config, &initial.addresses)?;
    drop(restored_ports);
    initial.managed.launch()?;
    let mut snapshot = Arc::new(initial);
    *snapshot.live.lock().unwrap() = Arc::downgrade(&snapshot);
    let mut extension_jobs = snapshot.extensions.scheduler();
    let metrics = Arc::new(Metrics::default());
    let admission = Arc::new(Mutex::new(Admission::default()));
    let (current, receiver) = watch::channel(snapshot.clone());
    let (stop, stopping) = watch::channel(false);
    let (commands, mut requests) = tokio::sync::mpsc::channel::<control::Command>(8);
    let app = web::App::new(receiver.clone(), metrics.clone(), commands, source)?;
    let mut tasks = JoinSet::new();
    let mut background = JoinSet::new();
    // With the bus listening, a reload may add nodes later. In a cluster
    // the leader fences and reconciles them (`cluster_runtime::lead`).
    if messaging_server.is_some() {
        background.spawn(snapshot.nodes.listen()?);
        if peer.is_none() {
            background.spawn(reconcile_nodes(receiver.clone()));
        }
    } else if peer.is_some() {
        // Without a QUIC listener a cluster peer still has the peer-nodes,
        // whose embedded agents report over the cluster's bus.
        background.spawn(snapshot.nodes.listen()?);
    }
    let (admin_commands, mut admin_requests) = mpsc::channel(16);
    background.spawn(permission_bus);
    background.spawn(messaging_controls.run(
        receiver.clone(),
        metrics.clone(),
        admin_commands.clone(),
        app.workflows.clone(),
    ));
    background.spawn(player_requests.run(receiver.clone(), app.workflows.clone()));
    background.spawn(network_requests.run(receiver.clone(), app.workflows.clone()));
    background.spawn(server_states.run(receiver.clone()));
    // Instance changes that followers hand to this peer while it leads, and
    // `rift admin cluster leave` naming this peer.
    let (forwarded_instances, mut forwarded_requests) =
        mpsc::channel::<(control::Operation, admin::Reply)>(8);
    let (leave, mut leaving) = mpsc::channel::<()>(1);
    match &peer {
        Some(peer) => {
            crate::cluster_runtime::lead(&peer.cluster, receiver.clone());
            peer.follow_keep_running(receiver.clone());
            let sender = forwarded_instances.clone();
            peer.coordination
                .set_instance_handler(Arc::new(move |request: serde_json::Value| {
                    let sender = sender.clone();
                    let answer: rift::managed::CoordinatorFuture<
                        Result<serde_json::Value, String>,
                    > = Box::pin(async move {
                        let operation = crate::cluster_runtime::decode_instance(&request)
                            .ok_or("unknown instance request")?;
                        let (reply, answer) = tokio::sync::oneshot::channel();
                        sender
                            .send((operation, reply))
                            .await
                            .map_err(|_| "the leader is shutting down".to_owned())?;
                        answer
                            .await
                            .map_err(|_| "the leader is shutting down".to_owned())?
                    });
                    answer
                }));
            // Moves, backups, restores and cache warming: followers hand
            // them to the leader, which commits moves in this loop.
            crate::cluster_runtime::serve_requests(
                peer,
                receiver.clone(),
                admin_commands.clone(),
                app.workflows.clone(),
            );
            let leave = leave.clone();
            peer.coordination.set_leave_handler(Arc::new(move || {
                let _ = leave.try_send(());
            }));
        }
        // Scheduled backups belong to the leader in a cluster.
        None => {
            background.spawn(crate::backups::schedule(receiver.clone()));
        }
    }
    // Keep visibility rules current as permissions change.
    background.spawn(snapshot.extensions.players().clone().watch());
    // Subscribe before any plugin starts so its first lifecycle change is
    // audited too.
    background.spawn(audit_plugins(
        snapshot.extensions.plugins().monitor().subscribe(),
        app.workflows.clone(),
    ));
    // Persistent plugins initialize once the control service answers and
    // before players connect; a plugin that cannot start fails startup.
    snapshot
        .extensions
        .plugins()
        .set_streams(snapshot.messaging_streams.clone());
    snapshot.extensions.plugins().start().await?;
    // Before the listener lines: connection diagnostics follow those.
    if let Some(warning) = crate::check::offline_mode(&snapshot.config) {
        log_warn!("{warning}");
    }
    for warning in snapshot.config.text.warnings() {
        log_warn!("{warning}");
    }
    for warning in snapshot.config.waiting_groups() {
        log_warn!("{warning}");
    }
    for (name, listener) in listeners {
        log_info!("listening on {}", listener.local_addr()?);
        tasks.spawn(accept(
            listener,
            name,
            receiver.clone(),
            stopping.clone(),
            metrics.clone(),
            admission.clone(),
        ));
    }
    let message_updates = message_handler
        .as_ref()
        .map(rift::message_script::MessageHandler::script_updates);
    let message_task = message_handler.map(|handler| tokio::spawn(handler.run()));
    if let Some(server) = &messaging_server {
        log_info!(
            "messaging QUIC on {}",
            server.local_addr().map_err(io::Error::other)?
        );
    }
    if let Some(listener) = admin_listener {
        log_info!("admin on {}", listener.local_addr()?);
        background.spawn(admin::serve(
            listener,
            snapshot.config.admin.clone().unwrap(),
            admin_secret.unwrap(),
            receiver.clone(),
            metrics.clone(),
            admin_commands,
            app.workflows.clone(),
        ));
    }
    services.commit(&snapshot.config, prepared, &app);
    crate::messaging_runtime::emit(
        &snapshot.messaging,
        "rift.events.lifecycle",
        serde_json::json!({"state":"ready"}),
    );
    let mut health = health_worker(
        snapshot.clone(),
        snapshot.addresses.clone(),
        metrics.clone(),
    );
    let mut failure = None;
    // `rift admin shutdown all` also stops servers with `keep_running`.
    let mut stop_kept = false;
    let mut service_check = tokio::time::interval(Duration::from_secs(1));
    let mut scaling_check = tokio::time::interval(Duration::from_millis(100));
    scaling_check.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mut scaler = crate::scaling::Scaler::default();
    let mut instance_change: Option<InstanceChange> = None;
    let mut reload_pending = false;
    loop {
        // How the scaler decided this round's instance change, if it did.
        let mut decided: Option<rift::cluster::leader::Acting> = None;
        let (operation, reply, admin_reply, actor) = tokio::select! {
            event = signals.next() => match event {
                Event::Shutdown => break,
                Event::Reload => {
                    if app.path.is_none() { log_warn!("reload ignored: no configuration file selected"); continue; }
                    if instance_change.is_some() { reload_pending = true; continue; }
                    (control::Operation::Reload, None, None, "signal".to_owned())
                }
            },
            _ = std::future::ready(()), if reload_pending && instance_change.is_none() => {
                reload_pending = false;
                (control::Operation::Reload, None, None, "signal".to_owned())
            }
            result = async { (&mut instance_change.as_mut().unwrap().task).await }, if instance_change.is_some() => {
                let change = instance_change.take().unwrap();
                let result = result.unwrap_or_else(|error| Err(control::Error::invalid(error)));
                let response = match result {
                    // The cluster leader ran it; its write reaches this peer
                    // through the registry, like any other.
                    Ok((_, response)) if response["forwarded"] == true || response["unchanged"] == true => Ok(response),
                    // What the leader wrote, followed here: no event of its own.
                    Ok((next, response)) if response["synced"] == true => {
                        publish(&mut snapshot, next, &current, &mut health, &metrics).await;
                        continue;
                    }
                    Ok((next, response)) => {
                        publish(&mut snapshot, next, &current, &mut health, &metrics).await;
                        // A cluster peer announced it when the write applied
                        // (`rift::instance_store::events`), like every peer.
                        if peer.is_none() {
                            instance_event(&snapshot, &response);
                        }
                        Ok(response)
                    }
                    Err(error) => Err(error),
                };
                if response.as_ref().is_ok_and(|response| response["unchanged"] == true) {
                    continue;
                }
                change.respond(response);
                continue;
            }
            // A cluster peer follows the registry the leader writes.
            update = next_update(&mut peer), if instance_change.is_none() => {
                let Some(update) = update else { continue };
                let (mut instances, mut moved, mut peer_nodes) = (None, None, None);
                let mut pending = Some(update);
                while let Some(update) = pending.take() {
                    match update {
                        crate::cluster_runtime::Update::Instances(ready) => instances = Some(ready),
                        crate::cluster_runtime::Update::Moved(entries) => moved = Some(entries),
                        crate::cluster_runtime::Update::PeerNodes(nodes) => peer_nodes = Some(nodes),
                    }
                    pending = peer.as_mut().and_then(|peer| peer.updates.try_recv().ok());
                }
                let active = snapshot.clone();
                instance_change = Some(InstanceChange {
                    task: tokio::spawn(crate::cluster_runtime::follow(active, instances, moved, peer_nodes)),
                    reply: None,
                    admin_reply: None,
                });
                continue;
            }
            Some((operation, reply)) = forwarded_requests.recv(), if instance_change.is_none() => (operation, None, Some(reply), "cluster".to_owned()),
            Some(()) = leaving.recv() => break,
            // Leave later mutations in their bounded queues until this
            // transaction has published its snapshot. Signals stay pollable.
            Some(command) = requests.recv(), if instance_change.is_none() => (command.operation, Some(command.reply), None, command.actor),
            Some(command) = admin_requests.recv(), if instance_change.is_none() => match command {
                admin::Command::Reload(reply) => (control::Operation::Reload, None, Some(reply), "local-admin".to_owned()),
                admin::Command::CreateInstance { group, reply } => (control::Operation::CreateInstance { group }, None, Some(reply), "local-admin".to_owned()),
                admin::Command::RemoveInstance { name, reply } => (control::Operation::RemoveInstance { name }, None, Some(reply), "local-admin".to_owned()),
                admin::Command::MoveInstance { commit, reply } => (control::Operation::MoveInstance(commit), None, Some(reply), "local-admin".to_owned()),
                admin::Command::Shutdown { ack, kept } => { stop_kept = kept; let _ = timeout(Duration::from_secs(2), ack).await; break; }
            },
            result = background.join_next(), if !background.is_empty() => {
                failure = Some(io::Error::other(format!("control service stopped unexpectedly: {result:?}")));
                break;
            }
            result = tasks.join_next() => {
                failure = Some(io::Error::other(format!("listener stopped unexpectedly: {result:?}")));
                break;
            }
            _ = scaling_check.tick(), if instance_change.is_none() => {
                // In a cluster only the leader scales, once it caught up
                // with its term, with the reservations the other peers
                // reported; an instance change it decides runs in that term.
                let coordination = peer.as_ref().map(|peer| &peer.coordination);
                let decision = rift::cluster::leader::decide(coordination, |remote| {
                    scaler.next_with(&snapshot, remote, Instant::now())
                });
                let Some(decision) = decision else { continue };
                match decision.change {
                    crate::scaling::Change::Instance(operation) => {
                        decided = Some(decision.acting);
                        (operation, None, None, "scaler".to_owned())
                    }
                    crate::scaling::Change::Start(name) => {
                        if let Err(error) = snapshot.managed.request_scale_start(&name) {
                            log_warn!("automatic start of {name} rejected: {error}");
                        }
                        continue;
                    }
                    crate::scaling::Change::Stop(name) => {
                        if let Err(error) = snapshot.managed.request_stop(&name) {
                            log_warn!("stop of {name} in a stopped group rejected: {error}");
                        }
                        continue;
                    }
                }
            }
            _ = service_check.tick() => {
                if messaging_server.as_ref().is_some_and(rift::messaging::quic::Server::is_finished) {
                    failure = Some(io::Error::other("QUIC messaging listener stopped unexpectedly"));
                    break;
                }
                if message_task.as_ref().is_some_and(JoinHandle::is_finished) {
                    failure = Some(io::Error::other("Lua message handler stopped unexpectedly"));
                    break;
                }
                if let Some(name) = services.failed() {
                    failure = Some(io::Error::other(format!("{name} listener stopped unexpectedly")));
                    break;
                }
                continue;
            }
        };
        if matches!(
            operation,
            control::Operation::CreateInstance { .. }
                | control::Operation::RemoveInstance { .. }
                | control::Operation::MoveInstance(_)
        ) {
            let active = snapshot.clone();
            let task = match &peer {
                None => tokio::spawn(async move { change_instance(operation, &active).await }),
                // The leader runs it in its term (the scaler's decision in
                // the term it was decided in, so a deposed leader's is
                // refused rather than handed to the next leader); a follower
                // asks the leader.
                Some(peer) => {
                    use rift::cluster::leader::Acting;
                    let coordination = peer.coordination.clone();
                    let acting = decided.unwrap_or_else(|| Acting::of(Some(&coordination)));
                    match acting {
                        Acting::Follows => tokio::spawn(crate::cluster_runtime::forward_change(
                            coordination,
                            operation,
                            active,
                        )),
                        acting => tokio::spawn(acting.run(crate::cluster_runtime::leader_change(
                            coordination,
                            operation,
                            actor,
                            active,
                        ))),
                    }
                }
            };
            instance_change = Some(InstanceChange {
                task,
                reply,
                admin_reply,
            });
            continue;
        }
        let action = match &operation {
            control::Operation::Reload => "reload",
            control::Operation::Rollback { .. } => "rollback",
            _ => "save",
        };
        let result = reconfigure(operation, &actor, &app, &snapshot, &services).await;
        let mut applied_without_plugins = false;
        let response = match result {
            Ok((next, prepared, node_change)) => {
                extension_jobs.shutdown().await;
                next.extensions.activate();
                extension_jobs = next.extensions.scheduler();
                // The plugin diff applies only now that the reload committed;
                // stopping and hot-reloading instances finishes in the background.
                let plugin_failure = match next.extensions.plugins().activate() {
                    Ok(work) => {
                        tokio::spawn(work);
                        None
                    }
                    Err(error) => Some(error.to_string()),
                };
                // Keep subscriptions and queued messages across script reloads.
                if let (Some(updates), Some(script)) = (&message_updates, &next.config.on_message) {
                    updates.send_replace(script.clone());
                }
                // Before publishing: the new generation may place instances
                // on an added node. Checked in `reconfigure`, so this only
                // fails on a bug.
                if let Some(logins) = node_change
                    && let Err(error) = next.nodes.reconfigure(&next.config.nodes, logins)
                {
                    log_error!("node changes could not be applied: {error}");
                }
                // Turning authentication off deserves the startup warning too.
                let was_online = snapshot.config.authentication.online_mode;
                publish(&mut snapshot, next, &current, &mut health, &metrics).await;
                if was_online && let Some(warning) = crate::check::offline_mode(&snapshot.config) {
                    log_warn!("{warning}");
                }
                for warning in snapshot.config.text.warnings() {
                    log_warn!("{warning}");
                }
                for warning in snapshot.config.waiting_groups() {
                    log_warn!("{warning}");
                }
                // A configuration-derived write: the leader's in a cluster.
                if rift::cluster::leader::runs_here() {
                    snapshot.prune_groups();
                }
                services.commit(&snapshot.config, prepared, &app);
                // Reconfiguration always reads a source; never record an empty one.
                if let Some(source) = snapshot.source.as_deref()
                    && let Err(error) = app.workflows.deploy_async(source, &actor, action).await
                {
                    log_error!(
                        "configuration applied but deployment history could not be written: {error}"
                    );
                }
                metrics.reloads.inc();
                crate::messaging_runtime::emit(
                    &snapshot.messaging,
                    "rift.events.reload",
                    serde_json::json!({"revision":snapshot.revision}),
                );
                match plugin_failure {
                    None => {
                        log_info!("configuration reloaded");
                        Ok(snapshot.revision.clone())
                    }
                    // The configuration is committed and cannot be taken
                    // back, so say exactly what did and did not happen
                    // instead of reporting a clean reload.
                    Some(error) => {
                        applied_without_plugins = true;
                        metrics.reload_failures.inc();
                        let message = format!(
                            "configuration applied as revision {}, but plugins were not updated and the previous plugins keep running: {error}",
                            snapshot.revision
                        );
                        log_error!("{message}");
                        Err(control::Error {
                            status: 500,
                            message,
                        })
                    }
                }
            }
            // A cluster deployment that waits for this peer's restart.
            Err(error) if error.is_pending_restart() => {
                log_info!("configuration deployed: {}", error.message);
                Err(error)
            }
            Err(error) => {
                metrics.reload_failures.inc();
                log_warn!("reload rejected: {}", error.message);
                Err(error)
            }
        };
        if actor == "signal" {
            let (outcome, status) = match &response {
                Ok(_) => ("accepted", 200),
                Err(error) if error.is_pending_restart() => ("pending restart", error.status),
                Err(error) if applied_without_plugins => ("failed", error.status),
                Err(error) => ("rejected", error.status),
            };
            if let Err(error) = app
                .workflows
                .audit_async("signal", "reload", "", outcome, status)
                .await
            {
                log_error!("signal reload audit failed: {error}");
            }
        }
        if let Some(reply) = admin_reply {
            let response = match &response {
                Err(error) if error.is_pending_restart() => Ok(serde_json::json!({
                    "reloaded": false,
                    "deployed": true,
                    "pending_restart": error.message.clone(),
                })),
                response => response.as_ref()
                    .map(|revision| serde_json::json!({"reloaded":true,"revision":revision,"existing_sessions":"preserved"}))
                    .map_err(|error| if applied_without_plugins {
                        error.message.clone()
                    } else {
                        format!("reload rejected; previous configuration retained: {}", error.message)
                    }),
            };
            let _ = reply.send(response);
        }
        if let Some(reply) = reply {
            let _ = reply.send(response);
        }
    }
    // Stop accepting configuration commands before draining proxy sessions.
    admin_requests.close();
    while let Ok(command) = admin_requests.try_recv() {
        match command {
            admin::Command::Reload(reply)
            | admin::Command::CreateInstance { reply, .. }
            | admin::Command::RemoveInstance { reply, .. }
            | admin::Command::MoveInstance { reply, .. } => {
                let _ = reply.send(Err("proxy is shutting down".into()));
            }
            admin::Command::Shutdown { .. } => {}
        }
    }
    requests.close();
    while let Ok(command) = requests.try_recv() {
        let _ = command.reply.send(Err(control::Error {
            status: 503,
            message: "proxy shutting down".into(),
        }));
    }
    forwarded_requests.close();
    while let Ok((_, reply)) = forwarded_requests.try_recv() {
        let _ = reply.send(Err("the cluster leader is shutting down".into()));
    }
    stop.send_replace(true);
    // A cluster peer stops taking logins with its listeners, and hands the
    // leadership to another voter before its sessions drain.
    if let Some(peer) = &peer {
        peer.hand_over().await;
    }
    rift::software::cancel_downloads();
    crate::messaging_runtime::emit(
        &snapshot.messaging,
        "rift.events.lifecycle",
        serde_json::json!({"state":"draining"}),
    );
    log_info!("draining {} connections", metrics.active.get());
    extension_jobs.shutdown().await;
    if let Some(sweeper) = permission_sweeper {
        sweeper.abort();
    }
    if let Some(task) = message_task {
        task.abort();
        let _ = task.await;
    }
    if let Some(server) = messaging_server {
        server.shutdown().await;
    }
    snapshot.health.retire();
    if let Some(task) = health {
        task.abort();
        let _ = task.await;
    }
    let drained = async { while tasks.join_next().await.is_some() {} };
    tokio::select! {
        result = timeout(snapshot.config.shutdown_timeout, drained) => {
            if result.is_err() {
                metrics.forced_shutdowns.inc();
                log_warn!("shutdown deadline reached; closing {} connections", metrics.active.get());
            }
        }
        _ = signals.shutdown() => {
            metrics.forced_shutdowns.inc();
            log_warn!("second shutdown signal; closing remaining connections");
        }
    }
    tasks.shutdown().await;
    background.shutdown().await;
    services.shutdown().await;
    // Sessions are gone; give each plugin its shutdown grace period.
    snapshot.extensions.plugins().shutdown().await;
    // Do not abort or detach an instance transaction: filesystem work and
    // process retirement must finish. A newly registered child then belongs
    // to the managed shutdown below, just like all existing children.
    if let Some(mut change) = instance_change {
        let result = (&mut change.task)
            .await
            .unwrap_or_else(|error| Err(control::Error::invalid(error)));
        let response = result.map(|(next, response)| {
            snapshot = next;
            response
        });
        change.respond(response);
    }
    if stop_kept {
        snapshot.managed.shutdown_all().await;
    } else {
        snapshot.managed.shutdown().await;
    }
    // The sessions are gone and their claims released: leave the cluster.
    if let Some(peer) = peer.take() {
        peer.shutdown().await;
    }
    log_info!("shutdown complete");
    match failure {
        Some(error) => Err(error),
        None => Ok(()),
    }
}

/// The next change a cluster peer follows (see `cluster_runtime::follow`);
/// never on a single Rift.
async fn next_update(
    peer: &mut Option<crate::cluster_runtime::Peer>,
) -> Option<crate::cluster_runtime::Update> {
    match peer {
        Some(peer) => peer.updates.recv().await,
        None => std::future::pending().await,
    }
}

fn check_bound_loops(config: &Config, addresses: &[SocketAddr]) -> io::Result<()> {
    for backend in config.backends.values() {
        for address in addresses {
            backend.check_loop(*address)?;
        }
    }
    Ok(())
}

enum Event {
    Reload,
    Shutdown,
}

#[cfg(unix)]
struct Signals {
    interrupt: tokio::signal::unix::Signal,
    terminate: tokio::signal::unix::Signal,
    reload: tokio::signal::unix::Signal,
}
#[cfg(unix)]
impl Signals {
    fn new() -> io::Result<Self> {
        use tokio::signal::unix::{SignalKind, signal};
        Ok(Self {
            interrupt: signal(SignalKind::interrupt())?,
            terminate: signal(SignalKind::terminate())?,
            reload: signal(SignalKind::hangup())?,
        })
    }
    async fn next(&mut self) -> Event {
        tokio::select! { _ = self.interrupt.recv() => Event::Shutdown, _ = self.terminate.recv() => Event::Shutdown, _ = self.reload.recv() => Event::Reload }
    }
    async fn shutdown(&mut self) {
        tokio::select! { _ = self.interrupt.recv() => {}, _ = self.terminate.recv() => {} }
    }
}
#[cfg(windows)]
struct Signals {
    interrupt: tokio::signal::windows::CtrlC,
    reload: tokio::signal::windows::CtrlBreak,
}
#[cfg(windows)]
impl Signals {
    fn new() -> io::Result<Self> {
        Ok(Self {
            interrupt: tokio::signal::windows::ctrl_c()?,
            reload: tokio::signal::windows::ctrl_break()?,
        })
    }
    async fn next(&mut self) -> Event {
        tokio::select! { _ = self.interrupt.recv() => Event::Shutdown, _ = self.reload.recv() => Event::Reload }
    }
    async fn shutdown(&mut self) {
        self.interrupt.recv().await;
    }
}
