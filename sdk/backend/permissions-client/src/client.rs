//! One worker tracks active players for every handle. No network or disk I/O
//! runs under the game-facing lock. A monotonic session serial protects
//! against an old batch completing after a player has left and rejoined.
use std::{
    borrow::Cow,
    collections::HashMap,
    future::pending,
    io,
    sync::{Arc, Mutex, PoisonError, RwLock, RwLockReadGuard, RwLockWriteGuard},
    time::{Duration, Instant},
};

use rift_messaging::{Client as Bus, Message, RemoteSubscription};
use rift_permissions::{
    Applied, Change, ChangeEvent, CompiledSubject, ContextSet, MetaView, Preview, Replica,
    Tristate, Uuid,
    context::{GROUP, SERVER},
    unix_now,
    wire::{
        self, ApplyRequest, CommandArgsReply, CommandArgsRequest, CommandReply, CommandRequest,
        ContextReport, ErrorCode, ErrorReply, GroupInfo, GroupsGetRequest, GroupsReply, HelloReply,
        HelloRequest, RegisteredPermission, Reply, ResyncRequest, SubjectBatchRequest,
    },
};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::json;
use tokio::{
    sync::{Notify, watch},
    task::JoinHandle,
    time::{sleep, timeout},
};

use crate::{
    BoxFuture, Config, Error, Listener, Listeners, RiftPermissions,
    offline::Offline,
    prelogin::{self, PreLogin, Version},
};

const VERSION: &str = concat!("rift-permissions-client/", env!("CARGO_PKG_VERSION"));

struct Player {
    serial: u64,
    prelogin_deadline: Option<Instant>,
    ready: bool,
    refused: bool,
    local_until: Option<u64>,
}

struct State {
    closed: bool,
    players: HashMap<Uuid, Player>,
    pre_login: PreLogin,
    serial: u64,
    version: Option<Version>,
    fresh_until: Option<Instant>,
    bus: Option<Bus>,
    offline: Offline,
    registrations: Option<Vec<RegisteredPermission>>,
}

impl State {
    fn available(&self) -> bool {
        !self.closed
            && self.version.is_some()
            && self.fresh_until.is_some_and(|until| Instant::now() < until)
            && self
                .bus
                .as_ref()
                .is_some_and(|bus| bus.connection().close_reason().is_none())
    }
}

struct Shared {
    config: Config,
    state: RwLock<State>,
    persistence: Mutex<()>,
    registering: tokio::sync::Mutex<()>,
    replica: Replica,
    changed: Notify,
    updated: watch::Sender<()>,
    changes: Listeners<ChangeEvent>,
    snapshots: Listeners<CompiledSubject>,
}

struct Worker(JoinHandle<()>);
impl Drop for Worker {
    fn drop(&mut self) {
        self.0.abort();
    }
}

/// Cloneable asynchronous permission service. Construct inside a Tokio runtime.
#[derive(Clone)]
pub struct Client {
    shared: Arc<Shared>,
    worker: Arc<Worker>,
}

fn invalid(error: impl std::fmt::Display) -> Error {
    Error::Transport(io::Error::new(
        io::ErrorKind::InvalidData,
        error.to_string(),
    ))
}

fn transport(error: io::Error) -> Error {
    match error.kind() {
        io::ErrorKind::PermissionDenied => Error::Rejected(ErrorReply {
            code: ErrorCode::Forbidden,
            error: error.to_string(),
        }),
        io::ErrorKind::TimedOut => Error::Timeout,
        _ if error.to_string() == "request timed out" => Error::Timeout,
        _ if error.to_string() == "no responders available" => Error::Unavailable,
        _ => Error::Transport(error),
    }
}

async fn request<T: DeserializeOwned>(
    bus: &Bus,
    subject: &str,
    body: impl Serialize,
    wait: Duration,
) -> Result<T, Error> {
    let payload = serde_json::to_vec(&body).map_err(invalid)?;
    let message = timeout(wait, bus.request(subject, payload.into(), wait))
        .await
        .map_err(|_| Error::Timeout)?
        .map_err(transport)?;
    serde_json::from_slice::<Reply<T>>(&message.payload)
        .map_err(invalid)?
        .into_result()
        .map_err(Error::Rejected)
}

impl Client {
    /// Fill unset connection settings from the managed server environment.
    pub fn start(config: Config) -> Result<Self, Error> {
        let config = config.with_environment();
        config.check_complete()?;
        let token = std::env::var(&config.token_env)
            .map_err(|_| Error::Config(format!("Missing {}", config.token_env)))?;
        Self::start_with_token(config, token)
    }

    /// Start with an explicit token instead of reading the environment.
    pub fn start_with_token(mut config: Config, token: impl Into<String>) -> Result<Self, Error> {
        let handle = tokio::runtime::Handle::try_current()
            .map_err(|_| Error::Config("start the client inside a Tokio runtime".into()))?;
        config.check_complete()?;
        let token = token.into();
        if !(32..=1024).contains(&token.len()) || token.bytes().any(|b| b.is_ascii_control()) {
            return Err(Error::Config(
                "expected a 32 to 1024 byte token without control characters".into(),
            ));
        }
        let mut contexts = ContextSet::new();
        contexts
            .insert(SERVER, &config.server)
            .map_err(|error| Error::Config(error.to_string()))?;
        if let Some(group) = &config.group {
            contexts
                .insert(GROUP, group)
                .map_err(|error| Error::Config(error.to_string()))?;
        }
        for wait in [config.join_timeout, config.request_timeout] {
            if !(1..=120_000).contains(&wait.as_millis()) {
                return Err(Error::Config(
                    "timeouts must be between 1 ms and 120 s".into(),
                ));
            }
        }
        if config.server_name.is_empty() {
            config.server_name = host(&config.address)?.to_owned();
        }
        let mut servers = Vec::new();
        for address in std::iter::once(&config.address).chain(&config.addresses) {
            let tls_name = if config.server_name == host(&config.address)? {
                host(address)?.to_owned()
            } else {
                host(address)?;
                config.server_name.clone()
            };
            let pair = (address.clone(), tls_name);
            if !servers.contains(&pair) {
                servers.push(pair);
            }
        }
        let tls = rift_messaging::tls_client_config(&config.ca)
            .map_err(|error| Error::Config(error.to_string()))?;
        let offline = Offline::load(&config.offline_policy)?;
        let replica = Replica::new();
        replica.sync_revision(offline.revision());
        let shared = Arc::new(Shared {
            config,
            state: RwLock::new(State {
                closed: false,
                players: HashMap::new(),
                pre_login: PreLogin::default(),
                serial: 0,
                version: None,
                fresh_until: None,
                bus: None,
                offline,
                registrations: None,
            }),
            persistence: Mutex::new(()),
            registering: tokio::sync::Mutex::new(()),
            replica,
            changed: Notify::new(),
            updated: watch::channel(()).0,
            changes: Listeners::default(),
            snapshots: Listeners::default(),
        });
        let worker = handle.spawn(shared.clone().run(servers, tls, token));
        Ok(Self {
            shared,
            worker: Arc::new(Worker(worker)),
        })
    }

    pub fn replica(&self) -> &Replica {
        &self.shared.replica
    }
    pub fn is_online(&self) -> bool {
        self.shared.read().available()
    }
    pub fn group(&self) -> Option<&str> {
        self.shared.config.group.as_deref()
    }

    pub async fn wait_online(&self, wait: Duration) -> bool {
        let mut changed = self.shared.updated.subscribe();
        timeout(wait, async {
            loop {
                if self.is_online() {
                    return true;
                }
                if self.shared.read().closed || changed.changed().await.is_err() {
                    return false;
                }
            }
        })
        .await
        .unwrap_or(false)
    }

    fn track(&self, id: Uuid, online: bool) {
        let mut state = self.shared.write();
        if state.closed {
            return;
        }
        state.serial = state.serial.wrapping_add(1);
        let serial = state.serial;
        let deadline = (!online).then(|| Instant::now() + Duration::from_secs(60));
        let player = state.players.entry(id).or_insert(Player {
            serial,
            prelogin_deadline: deadline,
            ready: false,
            refused: false,
            local_until: None,
        });
        if online || player.prelogin_deadline.is_some() {
            player.prelogin_deadline = deadline;
        }
        drop(state);
        self.shared.changed.notify_one();
    }

    /// Track a pre-login snapshot for up to one minute unless promoted with [Self::joined].
    pub async fn pre_login(&self, id: Uuid) -> bool {
        self.load(id, false).await
    }

    /// Track a player and wait up to the join timeout. A false result means
    /// that the offline policy applies until a proxy snapshot arrives.
    pub async fn join(&self, id: Uuid) -> bool {
        self.load(id, true).await
    }

    async fn load(&self, id: Uuid, online: bool) -> bool {
        let mut changed = self.shared.updated.subscribe();
        self.track(id, online);
        let ready = timeout(self.shared.config.join_timeout, async {
            loop {
                {
                    let state = self.shared.read();
                    let Some(player) = state.players.get(&id) else {
                        return false;
                    };
                    if state.closed || player.refused {
                        return false;
                    }
                    if state.available() && player.ready {
                        return true;
                    }
                }
                if changed.changed().await.is_err() {
                    return false;
                }
            }
        })
        .await
        .unwrap_or(false);
        if !ready {
            self.shared.use_offline(id);
        }
        ready
    }

    /// Start refreshing a player without waiting for the first snapshot.
    pub fn joined(&self, id: Uuid) {
        self.track(id, true);
        if !self.is_online() {
            self.shared.use_offline(id);
        }
    }

    pub fn leave(&self, id: Uuid) {
        let mut state = self.shared.write();
        state.pre_login.take(id);
        state.players.remove(&id);
        self.replica().remove(id);
        self.shared.updated.send_replace(());
    }

    /// The local subject, respecting the configured offline policy.
    pub fn subject(&self, id: Uuid) -> Option<Arc<CompiledSubject>> {
        let state = self.shared.read();
        let player = state.players.get(&id)?;
        if state.closed || player.refused {
            return None;
        }
        if !player.ready && player.local_until.is_some_and(|until| unix_now() >= until) {
            drop(state);
            self.shared.use_offline(id);
            return self.replica().get(id);
        }
        if state.available() || !player.ready {
            self.replica().get(id)
        } else {
            state.offline.get(id)
        }
    }

    /// A named backend may act for its own players. A null actor needs control.
    pub async fn command(
        &self,
        actor: Option<Uuid>,
        line: impl Into<String>,
    ) -> Result<CommandReply, Error> {
        let reply = self
            .forward_command(CommandRequest {
                actor,
                line: line.into(),
            })
            .await?;
        Ok(CommandReply {
            accepted: reply.accepted,
            revision: reply.revision,
            text: reply.text,
        })
    }

    /// Forward tokenized arguments without the command name. The reply includes Adventure JSON.
    pub async fn command_args(
        &self,
        actor: Option<Uuid>,
        args: Vec<String>,
    ) -> Result<CommandArgsReply, Error> {
        self.forward_command(CommandArgsRequest { actor, args })
            .await
    }

    async fn forward_command(&self, cmd: impl Serialize) -> Result<CommandArgsReply, Error> {
        let reply: CommandArgsReply = self.shared.call(wire::COMMAND, cmd).await?;
        if reply.accepted {
            self.shared.changed.notify_one();
        }
        Ok(reply)
    }

    /// Replace the principal's registry. Confirmed registrations are replayed after reconnect.
    pub async fn register(&self, permissions: &[RegisteredPermission]) -> Result<usize, Error> {
        let _registration = self.shared.registering.lock().await;
        let count = register(
            &self.shared.bus()?,
            permissions,
            self.shared.config.request_timeout,
        )
        .await?;
        self.shared.write().registrations = Some(permissions.to_vec());
        Ok(count)
    }

    pub async fn report_context(&self, uuid: Uuid, contexts: ContextSet) -> Result<bool, Error> {
        self.shared
            .call(wire::CONTEXT, ContextReport { uuid, contexts })
            .await
    }

    pub async fn fetch_groups(&self, query: &GroupsGetRequest) -> Result<GroupsReply, Error> {
        self.shared.call(wire::GROUPS_GET, query).await
    }

    pub async fn hello(&self) -> Result<HelloReply, Error> {
        self.shared.call(wire::HELLO, self.shared.hello()).await
    }

    pub async fn resync(&self) -> Result<ResyncRequest, Error> {
        self.shared.call(wire::SYNC, json!({})).await
    }

    /// Validate and count effects without recording a revision.
    pub async fn preview(&self, actor: Option<Uuid>, change: Change) -> Result<Preview, Error> {
        self.edit(actor, change, None, true).await
    }

    pub async fn apply_with_reason(
        &self,
        actor: Option<Uuid>,
        change: Change,
        reason: Option<String>,
    ) -> Result<Applied, Error> {
        let reply: Applied = self.edit(actor, change, reason, false).await?;
        if reply.ops > 0 {
            self.shared.changed.notify_one();
        }
        Ok(reply)
    }

    async fn edit<T: DeserializeOwned>(
        &self,
        actor: Option<Uuid>,
        change: Change,
        reason: Option<String>,
        dry_run: bool,
    ) -> Result<T, Error> {
        let change = change.normalized().map_err(|error| {
            Error::Rejected(ErrorReply {
                code: ErrorCode::InvalidRequest,
                error: error.to_string(),
            })
        })?;
        let mut body = serde_json::to_value(ApplyRequest {
            actor_uuid: actor,
            change,
            reason,
        })
        .map_err(invalid)?;
        if dry_run {
            body["dry_run"] = json!(true);
        }
        self.shared.call(wire::APPLY, body).await
    }

    pub fn on_snapshot(
        &self,
        listener: impl Fn(&CompiledSubject) + Send + Sync + 'static,
    ) -> Listener {
        self.shared.snapshots.add(listener)
    }

    pub fn shutdown(&self) -> Result<(), Error> {
        self.worker.0.abort();
        {
            let mut state = self.shared.write();
            state.closed = true;
            if let Some(bus) = state.bus.take() {
                bus.close();
            }
            state.players.clear();
            state.pre_login = PreLogin::default();
            self.shared.updated.send_replace(());
        }
        self.shared.persist().map_err(Error::Transport)
    }

    fn active<'a>(&self, contexts: &'a ContextSet) -> Cow<'a, ContextSet> {
        if contexts.get(SERVER).is_some() {
            return Cow::Borrowed(contexts);
        }
        let mut active = contexts.clone();
        let cfg = &self.shared.config;
        active
            .insert(SERVER, &cfg.server)
            .expect("validated server");
        if let Some(group) = &cfg.group
            && contexts.get(GROUP).is_none()
        {
            active.insert(GROUP, group).expect("validated group");
        }
        Cow::Owned(active)
    }
}

impl RiftPermissions for Client {
    fn check(&self, id: Uuid, node: &str, contexts: &ContextSet) -> Tristate {
        self.subject(id).map_or(Tristate::Undefined, |subject| {
            subject.check(node, &self.active(contexts), unix_now())
        })
    }

    fn meta(&self, id: Uuid, contexts: &ContextSet) -> Option<MetaView> {
        Some(self.subject(id)?.meta(&self.active(contexts), unix_now()))
    }

    fn primary_group(&self, id: Uuid) -> Option<String> {
        Some(self.subject(id)?.primary_group.clone())
    }

    fn groups(&self, id: Uuid, contexts: &ContextSet) -> Vec<String> {
        let Some(subject) = self.subject(id) else {
            return Vec::new();
        };
        subject
            .groups(&self.active(contexts), unix_now())
            .into_iter()
            .map(str::to_owned)
            .collect()
    }

    fn group_list(&self) -> Arc<Vec<GroupInfo>> {
        self.replica().groups().1
    }
    fn on_change(&self, listener: Box<dyn Fn(&ChangeEvent) + Send + Sync>) -> Listener {
        self.shared.changes.add(listener)
    }
    fn preview(
        &self,
        actor: Option<Uuid>,
        change: Change,
    ) -> BoxFuture<'_, Result<Preview, Error>> {
        Box::pin(Client::preview(self, actor, change))
    }
    fn apply_with_reason(
        &self,
        actor: Option<Uuid>,
        change: Change,
        reason: Option<String>,
    ) -> BoxFuture<'_, Result<Applied, Error>> {
        Box::pin(Client::apply_with_reason(self, actor, change, reason))
    }
    fn revision(&self) -> u64 {
        self.replica().revision()
    }
}

fn host(address: &str) -> Result<&str, Error> {
    let bad = || Error::Config("expected a Rift bus address in host:port form".into());
    let (host, port) = address.rsplit_once(':').ok_or_else(bad)?;
    let host = host.trim_matches(['[', ']']);
    if host.is_empty() || port.parse::<u16>().unwrap_or_default() == 0 {
        return Err(bad());
    }
    Ok(host)
}

async fn register(
    bus: &Bus,
    permissions: &[RegisteredPermission],
    wait: Duration,
) -> Result<usize, Error> {
    #[derive(Deserialize)]
    struct Registered {
        registered: usize,
    }
    if permissions.len() > 4096 {
        return Err(Error::Config(
            "a backend can register up to 4096 nodes".into(),
        ));
    }
    let mut names = std::collections::HashSet::new();
    for permission in permissions {
        let name = rift_permissions::node::normalize_node(&permission.node)
            .map_err(|error| Error::Config(error.to_string()))?;
        if !names.insert(name)
            || permission
                .description
                .as_ref()
                .is_some_and(|s| s.len() > 256)
            || permission.plugin.as_ref().is_some_and(|s| s.len() > 64)
        {
            return Err(Error::Config(
                "duplicate node or oversized registration metadata".into(),
            ));
        }
    }
    // Even a full set of legal declarations can exceed one bus frame.
    // Send at least one request so an empty set clears stale registrations.
    let mut total = 0;
    for start in (0..permissions.len().max(1)).step_by(256) {
        let end = (start + 256).min(permissions.len());
        let body = json!({"permissions":&permissions[start..end], "append":start != 0});
        total += request::<Registered>(bus, wire::REGISTER, body, wait)
            .await?
            .registered;
    }
    Ok(total)
}

async fn connect(
    address: &str,
    name: &str,
    tls: &quinn::ClientConfig,
    token: &str,
    wait: Duration,
) -> Result<Bus, Error> {
    let resolved = timeout(wait, tokio::net::lookup_host(address))
        .await
        .map_err(|_| Error::Timeout)?
        .map_err(transport)?;
    let mut last = Error::Unavailable;
    for addr in resolved {
        match timeout(wait, Bus::connect(addr, name, tls.clone(), token)).await {
            Ok(Ok(bus)) => return Ok(bus),
            Ok(Err(error)) => last = transport(error),
            Err(_) => last = Error::Timeout,
        }
    }
    Err(last)
}

// Minimal read-only principals can omit event grants. The revision watch is
// authoritative even for a client with subscriptions, including missed pushes.
async fn subscribe(
    bus: &Bus,
    subject: &str,
    wait: Duration,
) -> Result<Option<RemoteSubscription>, Error> {
    match timeout(wait, bus.subscribe(subject, None))
        .await
        .map_err(|_| Error::Timeout)?
    {
        Ok(subscription) => Ok(Some(subscription)),
        Err(error) if error.kind() == io::ErrorKind::PermissionDenied => Ok(None),
        Err(error) => Err(transport(error)),
    }
}

async fn receive(subscription: &mut Option<RemoteSubscription>) -> Result<Message, Error> {
    match subscription {
        Some(subscription) => subscription.recv().await.map_err(transport),
        None => pending().await,
    }
}

impl Shared {
    fn read(&self) -> RwLockReadGuard<'_, State> {
        self.state.read().unwrap_or_else(PoisonError::into_inner)
    }

    fn write(&self) -> RwLockWriteGuard<'_, State> {
        self.state.write().unwrap_or_else(PoisonError::into_inner)
    }

    fn bus(&self) -> Result<Bus, Error> {
        let state = self.read();
        if !state.available() {
            return Err(Error::Unavailable);
        }
        state.bus.clone().ok_or(Error::Unavailable)
    }

    async fn call<T: DeserializeOwned>(
        &self,
        subject: &str,
        body: impl Serialize,
    ) -> Result<T, Error> {
        request(&self.bus()?, subject, body, self.config.request_timeout).await
    }

    fn hello(&self) -> HelloRequest {
        HelloRequest {
            server: self.config.server.clone(),
            revision: self.replica.revision(),
            client_version: VERSION.into(),
        }
    }

    fn expire_pending(&self) {
        let now = Instant::now();
        let mut state = self.write();
        state.pre_login.prune(now);
        state.players.retain(|id, player| {
            let keep = player.prelogin_deadline.is_none_or(|end| end > now);
            if !keep {
                self.replica.remove(*id);
            }
            keep
        });
    }

    fn use_offline(&self, id: Uuid) {
        let mut state = self.write();
        let now = unix_now();
        let Some(player) = state.players.get(&id) else {
            return;
        };
        if state.closed
            || player.refused
            || player.ready
            || (self.replica.contains(id) && player.local_until.is_none_or(|until| until > now))
        {
            return;
        }
        if let Some(subject) = state.offline.get(id) {
            let until = state.offline.next_expiry(now);
            state
                .players
                .get_mut(&id)
                .expect("still tracked")
                .local_until = until;
            self.replica.remove(id);
            self.replica.insert(subject.clone());
            drop(state);
            self.snapshots.emit(&subject);
        }
    }

    fn disconnect(&self) {
        let ids = {
            let mut state = self.write();
            state.fresh_until = None;
            state.pre_login = PreLogin::default();
            if let Some(bus) = state.bus.take() {
                bus.close();
            }
            self.replica.clear_groups();
            for (id, player) in &mut state.players {
                player.ready = false;
                self.replica.remove(*id);
            }
            state.players.keys().copied().collect::<Vec<_>>()
        };
        for id in ids {
            self.use_offline(id);
        }
        self.updated.send_replace(());
    }

    fn persist(&self) -> io::Result<()> {
        let _writer = self
            .persistence
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        let write = self.write().offline.take_write();
        if let Some((path, snapshot)) = write
            && let Err(error) = snapshot.write(&path)
        {
            self.write().offline.retry();
            return Err(io::Error::new(
                error.kind(),
                format!("{}: {error}", path.display()),
            ));
        }
        Ok(())
    }

    async fn run(
        self: Arc<Self>,
        servers: Vec<(String, String)>,
        tls: quinn::ClientConfig,
        token: String,
    ) {
        let mut backoff = Duration::from_millis(250);
        let mut tried = 0;
        let mut logged = false;
        for (address, name) in servers.iter().cycle() {
            self.expire_pending();
            let result =
                match connect(address, name, &tls, &token, self.config.request_timeout).await {
                    Ok(bus) => {
                        let result = self.serve(&bus).await;
                        if self.read().bus.is_some() {
                            tried = 0;
                            logged = false;
                            backoff = Duration::from_millis(250);
                        }
                        self.disconnect();
                        result
                    }
                    Err(error) => Err(error),
                };
            if self.read().closed {
                return;
            }
            if !logged && let Err(error) = result {
                log::warn!("Rift permissions unavailable: {error}. Applying the offline policy.");
                logged = true;
            }
            tried += 1;
            if tried >= servers.len() {
                sleep(backoff).await;
                tried = 0;
                backoff = (backoff * 2).min(Duration::from_secs(10));
            }
        }
    }

    async fn serve(self: &Arc<Self>, bus: &Bus) -> Result<(), Error> {
        let wait = self.config.request_timeout;
        let mut updates = subscribe(bus, wire::UPDATE, wait).await?;
        let mut pushes = subscribe(bus, wire::UPDATE_ALL, wait).await?;
        match request::<HelloReply>(bus, wire::HELLO, self.hello(), wait).await {
            Ok(reply) if reply.protocol != wire::PROTOCOL_VERSION => {
                return Err(invalid("unsupported permission protocol"));
            }
            Ok(reply) if reply.now.abs_diff(unix_now()) > 30 => {
                log::warn!("Rift clock skew exceeds 30s. Check node expiry times.")
            }
            Ok(_) | Err(Error::Rejected(_)) => {}
            Err(error) => return Err(error),
        }
        let permissions = self.read().registrations.clone();
        if let Some(permissions) = permissions
            && let Err(error) = register(bus, &permissions, wait).await
        {
            log::warn!("Could not restore permission registrations: {error}");
        }
        let connection = bus.connection();
        loop {
            self.synchronize(bus).await?;
            if self.read().closed {
                return Ok(());
            }
            // Run filesystem operations away from Tokio's I/O worker.
            if self.read().offline.dirty() {
                let shared = self.clone();
                if let Err(error) = tokio::task::spawn_blocking(move || shared.persist())
                    .await
                    .map_err(invalid)?
                {
                    log::warn!("Cannot save Rift permission snapshots: {error}");
                }
            }
            tokio::select! {
                _ = sleep(Duration::from_secs(1)) => (),
                _ = self.changed.notified() => (),
                reason = connection.closed() => return Err(transport(io::Error::other(reason))),
                update = receive(&mut updates) => {
                    match serde_json::from_slice::<ChangeEvent>(&update?.payload) {
                        Ok(event) => self.changes.emit(&event),
                        Err(error) => log::warn!("Ignoring invalid permission change event: {error}"),
                    }
                }
                push = receive(&mut pushes) => {
                    // A publication can arrive from a different peer. Never
                    // install a snapshot ahead of this connection's watch.
                    let message = push?;
                    if message.subject.as_ref() == wire::RESYNC {
                        let _ = request::<HelloReply>(bus, wire::HELLO, self.hello(), wait).await;
                    } else if let Some(id) = wire::parse_update_subject(&message.subject) {
                        let mut state = self.write();
                        if !state.closed && !state.players.contains_key(&id) {
                            state.pre_login.offer(id, message, Instant::now());
                        }
                    }
                }
            }
        }
    }

    async fn synchronize(&self, bus: &Bus) -> Result<(), Error> {
        self.expire_pending();
        let wait = self.config.request_timeout;
        let version: Version = request(bus, wire::REVISION, json!({"watch":true}), wait).await?;
        let (refresh, mut work) = {
            let mut state = self.write();
            if state.closed {
                return Ok(());
            }
            let changed = state.version.as_ref() != Some(&version);
            let refresh = changed || state.bus.is_none();
            if refresh {
                let invalidate = changed && state.version.is_some();
                state.offline.advance(version.revision, invalidate);
                self.replica.sync_revision(version.revision);
                self.replica.clear_groups();
                for (id, player) in &mut state.players {
                    player.ready = false;
                    player.refused = false;
                    self.replica.remove(*id);
                }
            }
            let State {
                offline, players, ..
            } = &mut *state;
            offline.prune(Instant::now(), |uuid| players.contains_key(uuid));
            state.version = Some(version.clone());
            state.bus = Some(bus.clone());
            state.fresh_until = Some(Instant::now() + wait + Duration::from_secs(2));
            let State {
                players, pre_login, ..
            } = &mut *state;
            pre_login.prune(Instant::now());
            let work = players
                .iter()
                .filter(|(_, p)| !p.ready && !p.refused)
                .map(|(id, p)| (*id, p.serial, pre_login.take(*id)))
                .collect::<Vec<_>>();
            (refresh, work)
        };
        if refresh {
            let groups =
                request::<GroupsReply>(bus, wire::GROUPS_GET, GroupsGetRequest::default(), wait)
                    .await;
            if let Ok(reply) = groups
                && reply.revision == version.revision
            {
                self.replica.set_groups(reply.revision, reply.groups);
            }
            self.updated.send_replace(());
        }
        let mut reused = false;
        work.retain_mut(|(id, serial, push)| {
            if let Some(subject) = push
                .take()
                .and_then(|message| prelogin::decode(*id, message, &version))
            {
                self.install(*serial, subject);
                reused = true;
                return false;
            }
            true
        });
        if reused {
            self.updated.send_replace(());
        }
        let mut size = 16;
        while !work.is_empty() {
            let batch = &work[work.len().saturating_sub(size)..];
            let body = SubjectBatchRequest {
                uuids: batch.iter().map(|(id, ..)| *id).collect(),
            };
            let subjects: Vec<CompiledSubject> =
                match request(bus, wire::SUBJECT_GET, body, wait).await {
                    Ok(items) => items,
                    Err(Error::Rejected(_)) if batch.len() > 1 => {
                        size = batch.len() / 2;
                        continue;
                    }
                    Err(Error::Rejected(error)) => {
                        let (id, serial, _) = batch[0];
                        let mut state = self.write();
                        if let Some(player) = state.players.get_mut(&id)
                            && player.serial == serial
                        {
                            player.refused = true;
                            state.offline.forget(id);
                            self.replica.remove(id);
                            log::warn!("Rift refused the permission snapshot for {id}: {error}");
                        }
                        work.pop();
                        self.updated.send_replace(());
                        continue;
                    }
                    Err(error) => return Err(error),
                };
            if subjects.len() != batch.len()
                || subjects
                    .iter()
                    .zip(batch)
                    .any(|(s, (id, ..))| s.uuid != *id)
            {
                return Err(invalid("unexpected permission batch"));
            }
            if subjects
                .iter()
                .any(|subject| subject.revision != version.revision)
            {
                self.changed.notify_one();
                return Ok(());
            }
            for (subject, (_, serial, _)) in subjects.into_iter().zip(batch) {
                self.install(*serial, subject);
            }
            self.updated.send_replace(());
            work.truncate(work.len() - batch.len());
        }
        if refresh {
            let _ = request::<HelloReply>(bus, wire::HELLO, self.hello(), wait).await;
        }
        Ok(())
    }

    fn install(&self, serial: u64, subject: CompiledSubject) {
        let mut state = self.write();
        let id = subject.uuid;
        if state.available()
            && let Some(player) = state.players.get_mut(&id)
            && player.serial == serial
        {
            player.ready = true;
            player.local_until = None;
            let subject = Arc::new(subject);
            state.offline.remember(subject.clone());
            // Fallback or a forced refresh can have the same revision.
            self.replica.remove(id);
            self.replica.insert(subject.clone());
            drop(state);
            self.snapshots.emit(&subject);
        }
    }
}
