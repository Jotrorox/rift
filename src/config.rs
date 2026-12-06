use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    io::{self, Read},
    net::SocketAddr,
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

pub use crate::protocol::ClientVersions;
use crate::routing::{Backend, Mode, Routes};
use mlua::{Table, Value};
use tokio::sync::Semaphore;

pub use crate::message_script::MessageScript;
pub use crate::server_list::{ServerList, StatusScript};
pub use crate::{http_script::HttpScript, script::RouteScript};
pub use backups::{BackupTarget, Backups, DEFAULT_BACKUP_DIRECTORY, S3Target};
pub use cluster::ClusterConfig;
pub use managed::{
    InstanceMessaging, Isolation, IsolationMode, ManagedServer, MemoryLimit, ProcessEnvironment,
};
pub use messaging::{MessagingConfig, MessagingPrincipal, MessagingStream, MessagingSubscription};
pub use nodes::{
    DEFAULT_MIN_FREE_DISK_MB, LOCAL_NODE, NodeConfig, NodeSchedule, NodeSelector, Placement,
    default_token_env, valid_node_directory,
};
pub use permissions::PermissionsConfig;
pub use services::{
    Balance, GroupMode, GroupState, InstanceStorage, MovedServer, ServiceGroup, ServiceInstance,
    ServiceScaling,
};
pub use status::{
    StatusBackend, StatusConfig, StatusExposure, StatusLink, StatusPage, StatusPanels,
};
pub use templates::ServerTemplate;

mod backups;
mod cluster;
mod database;
mod managed;
mod messaging;
mod nodes;
mod permissions;
mod server_list;
mod services;
mod status;
mod tab_list;
mod templates;
mod text;

// Configuration evaluation includes cold VM setup and can be descheduled on
// busy hosts. Keep it bounded without applying the latency-sensitive callback
// deadline; the shared instruction, memory and source limits still apply.
const CONFIGURATION_TIMEOUT: Duration = Duration::from_secs(5);
/// Lua instructions available to the configuration, and again to each callback.
pub const LUA_INSTRUCTION_LIMIT: u32 = crate::script::INSTRUCTION_LIMIT;

/// CloudNet v4 layout: `local/versioncache`, `local/templates`,
/// `local/services` for persistent and `temp/services` for disposable servers.
pub const DEFAULT_SOFTWARE_CACHE: &str = "local/versioncache";
pub const DEFAULT_TEMPLATE_STORAGE: &str = "local/templates";
pub const DEFAULT_PERSISTENT_DIRECTORY: &str = "local/services/{name}";
pub const DEFAULT_DISPOSABLE_DIRECTORY: &str = "temp/services/{name}";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Config {
    pub listeners: BTreeMap<String, SocketAddr>,
    pub backends: BTreeMap<String, Backend>,
    pub managed_servers: BTreeMap<String, ManagedServer>,
    pub templates: BTreeMap<String, ServerTemplate>,
    /// Git repositories checked out into `template_storage/<name>`.
    pub template_sources: BTreeMap<String, crate::template_source::TemplateSource>,
    pub service_groups: BTreeMap<String, ServiceGroup>,
    pub instances: BTreeMap<String, ServiceInstance>,
    /// Servers of `managed_servers` that `rift admin move` put on another
    /// node than the Lua configuration names; their definitions and backends
    /// above already show where they run.
    pub moved_servers: BTreeMap<String, MovedServer>,
    /// Hosts running `rift node`; servers without a node run on this host.
    pub nodes: BTreeMap<String, NodeConfig>,
    /// The SQLite file of the instance database, unless `database` puts it
    /// on a PostgreSQL or MariaDB server.
    pub instance_database: PathBuf,
    /// `rift.config.database` with `backend = "postgres"` or `"mariadb"`;
    /// `None` for SQLite.
    pub database: Option<crate::database::ServerConfig>,
    /// Downloaded template software, like CloudNet's `local/versioncache`.
    pub software_cache: PathBuf,
    /// Template folders served by the web file browser (`local/templates`).
    pub template_storage: PathBuf,
    pub routes: BTreeMap<String, Route>,
    pub limits: Limits,
    pub authentication: Authentication,
    pub forwarding: Option<Forwarding>,
    pub on_route: Option<RouteScript>,
    pub extensions: Option<crate::extensions::ExtensionScript>,
    /// Persistent plugins from `rift.plugin(name, config)`, in call order.
    pub plugins: Vec<crate::plugins::PluginSpec>,
    pub on_http: Option<HttpScript>,
    pub on_message: Option<MessageScript>,
    /// Per-ping server-list overrides, run before any backend contact.
    pub on_status: Option<StatusScript>,
    pub messaging: Option<MessagingConfig>,
    pub fallbacks: BTreeMap<String, Vec<String>>,
    pub network: Network,
    pub rate_limit: Option<RateLimit>,
    pub login_rate_limit: Option<RateLimit>,
    pub proxy_protocol: Option<ProxyProtocol>,
    pub health_check: Option<HealthCheck>,
    pub status_cache: Option<StatusCache>,
    /// Rift-owned server-list responses; replaces backend status passthrough.
    pub server_list: Option<ServerList>,
    /// Rift-owned tab list header/footer and optional network-wide entries.
    pub tab_list: Option<crate::tab_list::TabList>,
    /// Permission store limits and the contexts backends may report.
    pub permissions: PermissionsConfig,
    pub metrics: Option<SocketAddr>,
    pub admin: Option<Admin>,
    pub maintenance: bool,
    /// The permission node whose holders may log in during maintenance;
    /// `None` turns everyone away before their identity is known.
    pub maintenance_permission: Option<String>,
    pub draining: BTreeSet<String>,
    /// Whether players may join backends that run another Minecraft version.
    pub translation: Translation,
    pub web: Option<WebConfig>,
    pub status: Option<StatusConfig>,
    pub shutdown_timeout: Duration,
    /// The theme, Rift's own messages (`text = { theme, messages }`) and the
    /// `messages.toml` catalogues of the enabled plugins.
    pub text: std::sync::Arc<crate::text::catalog::Catalog>,
    /// `players = { record_ip }`: whether the player directory remembers
    /// the address a player last joined from. Default `true`.
    pub record_ip: bool,
    /// `rift.config.cluster`: settings all cluster peers share. Inert
    /// without a `cluster.toml` beside the configuration.
    pub cluster: Option<ClusterConfig>,
    /// `backups`: snapshots of persistent instances on nodes.
    pub backups: Option<Backups>,
}

/// Protocol translation between players and backends on different Minecraft
/// versions, like ViaVersion and ViaBackwards on other proxies. On unless
/// configured otherwise.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Translation {
    /// Off: every backend is spoken to in the player's own protocol and
    /// accepts or refuses the player itself.
    pub enabled: bool,
    /// Ask backends without a declared `version` which one they run.
    pub detect: bool,
    /// The client versions translated for backends and service groups that
    /// do not set their own `translation`.
    pub clients: ClientVersions,
}

impl Default for Translation {
    fn default() -> Self {
        Self {
            enabled: true,
            detect: true,
            clients: ClientVersions::all(),
        }
    }
}

/// Gameplay destinations and access rules. An empty initial list retains the
/// ordinary route and its fallbacks. `initial` replaces only a default direct
/// route; hostname and explicit script selections retain their own policy.
/// Hubs are explicit destinations for `/hub` and outage recovery.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Network {
    /// Handle trusted backend BungeeCord plugin messages: transfers, queries,
    /// forwarding, chat messages and kicks.
    pub bungeecord: bool,
    pub initial: Vec<String>,
    pub hubs: Vec<String>,
    pub access: BTreeMap<String, ServerAccess>,
    /// What a backend kick in play does when no `kick` hook decides.
    pub on_kick: OnKick,
    /// The permission node `/server` requires; `None` lets every player use
    /// it. Access rules still decide which destinations a player may join.
    pub server_permission: Option<String>,
}

/// Built-in permission node required to transfer another player with
/// `/server <server> <player>`.
pub const SERVER_OTHERS_PERMISSION: &str = "rift.command.server.others";

/// `network.on_kick`: where a player a backend kicked goes.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum OnKick {
    /// Move the player to a hub or fallback and show the reason in chat;
    /// disconnect with the reason when none takes them.
    #[default]
    Hub,
    /// Disconnect with the backend's reason.
    Disconnect,
}

impl OnKick {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Hub => "hub",
            Self::Disconnect => "disconnect",
        }
    }
}

/// Names are matched without ASCII case. A deny entry always wins. Otherwise
/// a rule with no allow list, no groups and no permission is public; with any
/// of them a player needs to match one: be named in `allow`, be in one of
/// `groups` (directly or inherited) or hold `permission`. An explicitly empty
/// allow list with neither of the others denies everyone. Names are
/// authenticated only when online mode is enabled.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ServerAccess {
    pub allow: Option<Vec<String>>,
    pub deny: Vec<String>,
    /// Permission groups whose members may join, lowercase.
    pub groups: Vec<String>,
    /// A permission node whose holders may join.
    pub permission: Option<String>,
}

/// What access rules ask about a player beyond their name: the permission
/// store's answers in the contexts the proxy knows for them.
pub trait AccessSubject {
    /// Whether the player is in `group`, directly, inherited or `default`.
    fn in_group(&self, group: &str) -> bool;
    /// Whether `node` resolves to `true` for the player.
    fn holds(&self, node: &str) -> bool;
}

/// A player known only by name: in no group and holding no node.
pub struct NameOnly;

impl AccessSubject for NameOnly {
    fn in_group(&self, _: &str) -> bool {
        false
    }

    fn holds(&self, _: &str) -> bool {
        false
    }
}

/// Online authentication and player forwarding are enabled together. Existing
/// configurations retain their explicitly documented offline behavior.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Authentication {
    pub online_mode: bool,
    pub timeout: Duration,
    /// `false` withholds players' chat signing keys and sessions from
    /// backends, so that every backend treats their chat as unsigned.
    pub signed_chat: bool,
}

impl Default for Authentication {
    fn default() -> Self {
        Self {
            online_mode: false,
            timeout: Duration::from_secs(10),
            signed_chat: true,
        }
    }
}

/// How backends learn the authenticated player's UUID, skin and address.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ForwardingMode {
    /// Velocity modern forwarding: an HMAC-signed login plugin answer, 1.13+.
    Velocity,
    /// BungeeCord IP forwarding in the handshake, every version. Unsigned:
    /// backends must accept connections from Rift alone.
    BungeeCord,
    /// BungeeCord forwarding plus a BungeeGuard token property.
    BungeeGuard,
}

impl ForwardingMode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Velocity => "velocity",
            Self::BungeeCord => "bungeecord",
            Self::BungeeGuard => "bungeeguard",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        [Self::Velocity, Self::BungeeCord, Self::BungeeGuard]
            .into_iter()
            .find(|mode| mode.as_str() == value)
    }

    /// The oldest protocol a backend can receive this forwarding on.
    pub fn minimum_protocol(self) -> i32 {
        match self {
            // Login plugin messages arrived in 1.13.
            Self::Velocity => 393,
            Self::BungeeCord | Self::BungeeGuard => 0,
        }
    }

    /// What the variable named by `secret_env` holds.
    pub fn secret_name(self) -> Option<&'static str> {
        match self {
            Self::Velocity => Some("Velocity forwarding secret"),
            Self::BungeeGuard => Some("BungeeGuard token"),
            Self::BungeeCord => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Forwarding {
    pub mode: ForwardingMode,
    /// The configuration stores a variable name, never its secret value.
    /// `None` only for `bungeecord`, which has no secret.
    pub secret_env: Option<String>,
}

/// Listeners behind a load balancer that prepends a HAProxy PROXY protocol
/// v1/v2 header. Every connection to an affected listener must come from a
/// trusted proxy and start with a header; other sources are rejected, so
/// clients cannot bypass the proxy or claim another address.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProxyProtocol {
    /// Listener names; `None` applies the header requirement to every listener.
    pub listeners: Option<BTreeSet<String>>,
    pub trusted_proxies: Vec<crate::proxy_protocol::Network>,
}

impl ProxyProtocol {
    pub fn applies_to(&self, listener: &str) -> bool {
        self.listeners
            .as_ref()
            .is_none_or(|names| names.contains(listener))
    }

    pub fn trusts(&self, peer: std::net::IpAddr) -> bool {
        self.trusted_proxies
            .iter()
            .any(|network| network.contains(peer))
    }
}

impl ServerAccess {
    pub fn permits(&self, username: &str, subject: &dyn AccessSubject) -> bool {
        if self
            .deny
            .iter()
            .any(|name| name.eq_ignore_ascii_case(username))
        {
            return false;
        }
        if self.allow.is_none() && self.groups.is_empty() && self.permission.is_none() {
            return true;
        }
        self.allow
            .iter()
            .flatten()
            .any(|name| name.eq_ignore_ascii_case(username))
            || self.groups.iter().any(|group| subject.in_group(group))
            || self
                .permission
                .as_deref()
                .is_some_and(|node| subject.holds(node))
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Admin {
    pub listen: SocketAddr,
    pub token_env: String,
    pub permissions: BTreeSet<String>,
}

pub const ADMIN_PERMISSIONS: &[&str] = &[
    "status",
    "maintenance",
    "drain",
    "transfer",
    "reload",
    "shutdown",
    "servers",
    "plugins",
    "logs",
    "perms",
    // Membership changes, leadership transfers and backups of a cluster.
    "cluster",
];

/// Grants available to named `web.operators`.
pub const WEB_PERMISSIONS: &[&str] = &[
    "read",
    "logs",
    "console",
    "servers",
    "config",
    "deploy",
    "audit",
    "extensions",
    "files",
    "plugins",
    "perms",
    // Leadership transfers and drains of cluster peers.
    "cluster",
];

/// These grants can affect or reveal the whole proxy, so they require
/// unrestricted scope. Permission data is network-wide, so `perms` is here too.
const UNSCOPED_WEB_PERMISSIONS: &[&str] = &[
    "cluster",
    "config",
    "deploy",
    "extensions",
    "plugins",
    "perms",
];

/// Identities that Rift itself records in operator audit logs.
const RESERVED_OPERATOR_NAMES: &[&str] = &[
    "admin",
    "local",
    "anonymous",
    "system",
    "signal",
    "local-admin",
    "scaler",
];

/// Whether `name` can name an environment variable.
fn environment_name(name: &str) -> bool {
    let mut bytes = name.bytes();
    bytes
        .next()
        .is_some_and(|b| b.is_ascii_alphabetic() || b == b'_')
        && bytes.all(|b| b.is_ascii_alphanumeric() || b == b'_')
}

/// Whether `token` can be a web credential: 16..=4096 printable ASCII bytes.
fn web_token_usable(token: &str) -> bool {
    (16..=4096).contains(&token.len()) && token.bytes().all(|byte| byte.is_ascii_graphic())
}

/// A web credential given literally or through an environment variable,
/// which is read on every use: `None` while the variable is unset or holds
/// something that cannot be a token.
fn web_token<'a>(
    literal: Option<&'a str>,
    variable: Option<&str>,
) -> Option<std::borrow::Cow<'a, str>> {
    match (literal, variable) {
        (Some(token), _) => Some(token.into()),
        (None, Some(variable)) => std::env::var(variable)
            .ok()
            .filter(|token| web_token_usable(token))
            .map(Into::into),
        (None, None) => None,
    }
}

impl WebConfig {
    /// The administrator token, if one is configured and available.
    pub fn token(&self) -> Option<std::borrow::Cow<'_, str>> {
        web_token(self.token.as_deref(), self.token_env.as_deref())
    }

    /// Whether an administrator token is configured, set or not.
    pub fn has_token(&self) -> bool {
        self.token.is_some() || self.token_env.is_some()
    }

    /// `(field, variable)` of every credential read from the environment.
    pub fn token_variables(&self) -> Vec<(String, String)> {
        let mut variables = Vec::new();
        if let Some(variable) = &self.token_env {
            variables.push(("web.token_env".into(), variable.clone()));
        }
        for (name, operator) in &self.operators {
            if let Some(variable) = &operator.token_env {
                variables.push((format!("web.operators.{name}.token_env"), variable.clone()));
            }
        }
        variables
    }
}

impl WebOperator {
    /// This operator's token, if it is available.
    pub fn token(&self) -> Option<std::borrow::Cow<'_, str>> {
        web_token(self.token.as_deref(), self.token_env.as_deref())
    }
}

/// Optional administration service. Credentials are mandatory for non-loopback binds.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WebConfig {
    pub listen: SocketAddr,
    pub token: Option<String>,
    /// The environment variable holding the token instead of `token`, so the
    /// secret stays out of the Lua source.
    pub token_env: Option<String>,
    pub api: bool,
    pub ui: bool,
    pub operators: BTreeMap<String, WebOperator>,
    pub records_directory: Option<std::path::PathBuf>,
    /// HTTPS on `listen` itself, so remote nodes need no reverse proxy.
    pub tls: Option<WebTls>,
}

/// `web.tls`: where the web service's certificate and key come from. Both are
/// read again on every reload, so a renewed certificate applies on SIGHUP.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WebTls {
    /// `tls = true`: the message bus certificate and key, which node agents
    /// already trust through their `--ca` file.
    Messaging,
    /// `tls = { certificate = "...", private_key = "..." }`, relative to
    /// Rift's working directory like the messaging files.
    Files {
        certificate: std::path::PathBuf,
        private_key: std::path::PathBuf,
    },
}

impl Config {
    /// The certificate chain and private key files `web.tls` names, if the
    /// web service is enabled and serves HTTPS.
    pub fn web_tls_files(&self) -> Option<(&Path, &Path)> {
        match self.web.as_ref()?.tls.as_ref()? {
            WebTls::Messaging => {
                let messaging = self.messaging.as_ref()?;
                Some((
                    messaging.certificate.as_deref()?,
                    messaging.private_key.as_deref()?,
                ))
            }
            WebTls::Files {
                certificate,
                private_key,
            } => Some((certificate, private_key)),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WebOperator {
    /// Exactly one of `token` and `token_env` is set.
    pub token: Option<String>,
    pub token_env: Option<String>,
    pub permissions: BTreeSet<String>,
    /// None grants access to every group and static managed server.
    pub groups: Option<BTreeSet<String>>,
}

impl Default for WebConfig {
    fn default() -> Self {
        Self {
            listen: "127.0.0.1:8080".parse().unwrap(),
            token: None,
            token_env: None,
            api: true,
            ui: true,
            operators: BTreeMap::new(),
            records_directory: None,
            tls: None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RateLimit {
    pub per_ip_per_second: usize,
    pub per_ip_burst: usize,
    pub global_per_second: usize,
    pub global_burst: usize,
    pub max_ips: usize,
}

impl Default for RateLimit {
    fn default() -> Self {
        Self {
            per_ip_per_second: 20,
            per_ip_burst: 40,
            global_per_second: 200,
            global_burst: 400,
            max_ips: 65536,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HealthCheck {
    pub interval: Duration,
    pub timeout: Duration,
    pub unhealthy_threshold: usize,
    pub healthy_threshold: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct StatusCache {
    pub ttl: Duration,
    pub max_entries: usize,
    pub max_response_bytes: usize,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Route {
    Direct(String),
    Hostnames(BTreeMap<String, String>),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Limits {
    pub max_connections: usize,
    /// Open connections one IPv4 address or IPv6 /64 may hold at once.
    pub max_connections_per_address: usize,
    pub connect_timeout: Duration,
    pub buffer_size: usize,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            // Packet buffers grow as bytes arrive; budget for framed packets, sockets and runtime.
            max_connections: 1024,
            // One host must not be able to hold every slot, yet players behind
            // a shared NAT have to fit.
            max_connections_per_address: 256,
            connect_timeout: Duration::from_secs(5),
            buffer_size: 32 * 1024,
        }
    }
}

impl Default for Config {
    fn default() -> Self {
        Self::from_addresses("0.0.0.0:25565", "127.0.0.1:25566")
            .expect("built-in configuration is valid")
    }
}

impl Config {
    /// Every environment variable this configuration reads a secret from, as
    /// `(configuration field, variable name)`. Rift removes these from the
    /// environment of every process it starts (see [`crate::environment`]),
    /// and `rift check --strict` verifies that each is set.
    pub fn secret_variables(&self) -> Vec<(String, String)> {
        let mut variables = Vec::new();
        if let Some(variable) = self
            .database
            .as_ref()
            .and_then(crate::database::ServerConfig::url_variable)
        {
            variables.push(("database.url_env".into(), variable.to_owned()));
        }
        if let Some(secret_env) = self
            .forwarding
            .as_ref()
            .and_then(|forwarding| forwarding.secret_env.clone())
        {
            variables.push(("forwarding.secret_env".into(), secret_env));
        }
        if let Some(admin) = &self.admin {
            variables.push(("admin.token_env".into(), admin.token_env.clone()));
        }
        if let Some(messaging) = &self.messaging {
            for principal in &messaging.principals {
                variables.push((
                    format!("messaging.principals.{}.token_env", principal.name),
                    principal.token_env.clone(),
                ));
            }
        }
        for (name, node) in self.nodes.iter().filter(|(_, node)| !node.peer) {
            variables.push((format!("nodes.{name}.token_env"), node.token_env.clone()));
        }
        if let Some(Backups {
            target: BackupTarget::S3(s3),
            ..
        }) = &self.backups
        {
            variables.push((
                "backups.s3.access_key_env".into(),
                s3.access_key_env.clone(),
            ));
            variables.push((
                "backups.s3.secret_key_env".into(),
                s3.secret_key_env.clone(),
            ));
        }
        if let Some(web) = &self.web {
            variables.extend(web.token_variables());
        }
        if let Some(extensions) = &self.extensions {
            variables.extend(extensions.environment());
        }
        variables
    }

    /// The git sources whose checkout holds an asset of `template`.
    pub fn template_sources_of(
        &self,
        template: &ServerTemplate,
    ) -> Vec<(&String, &crate::template_source::TemplateSource)> {
        let assets = || {
            template
                .configs
                .iter()
                .chain(&template.plugins)
                .chain(&template.map)
                .chain(template.software.is_none().then_some(&template.server_jar))
        };
        self.template_sources
            .iter()
            .filter(|(name, _)| {
                let checkout = crate::template_source::checkout_path(&self.template_storage, name);
                std::path::absolute(&checkout)
                    .is_ok_and(|checkout| assets().any(|asset| asset.starts_with(&checkout)))
            })
            .collect()
    }

    pub fn from_addresses(listen: &str, backend: &str) -> io::Result<Self> {
        let config = Self {
            listeners: BTreeMap::from([("default".into(), address(listen, "listen")?)]),
            backends: BTreeMap::from([("default".into(), Backend::parse(backend)?)]),
            managed_servers: BTreeMap::new(),
            templates: BTreeMap::new(),
            template_sources: BTreeMap::new(),
            service_groups: BTreeMap::new(),
            instances: BTreeMap::new(),
            moved_servers: BTreeMap::new(),
            nodes: BTreeMap::new(),
            instance_database: PathBuf::from("rift.sqlite3"),
            database: None,
            software_cache: PathBuf::from(DEFAULT_SOFTWARE_CACHE),
            template_storage: PathBuf::from(DEFAULT_TEMPLATE_STORAGE),
            routes: BTreeMap::from([("default".into(), Route::Direct("default".into()))]),
            limits: Limits::default(),
            authentication: Authentication::default(),
            forwarding: None,
            on_route: None,
            extensions: None,
            plugins: Vec::new(),
            on_http: None,
            on_message: None,
            on_status: None,
            messaging: None,
            fallbacks: BTreeMap::new(),
            network: Network::default(),
            rate_limit: None,
            login_rate_limit: None,
            proxy_protocol: None,
            health_check: None,
            status_cache: None,
            server_list: None,
            tab_list: None,
            permissions: PermissionsConfig::default(),
            metrics: None,
            admin: None,
            maintenance: false,
            maintenance_permission: None,
            draining: BTreeSet::new(),
            translation: Translation::default(),
            web: None,
            status: None,
            shutdown_timeout: Duration::from_secs(30),
            text: std::sync::Arc::default(),
            record_ip: true,
            cluster: None,
            backups: None,
        };
        config.validate()?;
        Ok(config)
    }

    pub fn load(path: &Path) -> io::Result<Self> {
        Self::load_validated(path, true)
    }

    /// Startup validates after the durable instance names have been restored.
    pub fn load_unrestored(path: &Path) -> io::Result<Self> {
        Self::load_validated(path, false)
    }

    /// Load and validate like [`Config::load`], also returning the Lua
    /// instructions the configuration spends on every evaluation.
    pub fn check(path: &Path) -> io::Result<(Self, u32)> {
        let source = Self::read_source(path)?;
        let source = crate::script::ScriptSource::from_path(&source, path)
            .map_err(|error| invalid(format!("{}: {error}", path.display())))?;
        let directory = source.root.clone();
        Self::evaluate_source(source, &directory, None, true)
    }

    fn read_source(path: &Path) -> io::Result<String> {
        let mut source = String::new();
        let mut read = || -> io::Result<()> {
            if !fs::metadata(path)?.is_file() {
                return Err(invalid("configuration must be a regular file"));
            }
            fs::File::open(path)?
                .take(crate::script::MAX_SOURCE_BYTES as u64 + 1)
                .read_to_string(&mut source)?;
            Ok(())
        };
        read().map_err(|error| {
            io::Error::new(error.kind(), format!("{}: {error}", path.display()))
        })?;
        Ok(source)
    }

    fn load_validated(path: &Path, validate: bool) -> io::Result<Self> {
        let source = Self::read_source(path)?;
        if validate {
            Self::from_lua_at(&source, path)
        } else {
            Self::from_lua_at_unrestored(&source, path)
        }
    }

    /// Evaluate an in-memory script without access to local modules or plugins.
    pub fn from_lua(source: &str, name: &str) -> io::Result<Self> {
        Self::from_source(
            crate::script::ScriptSource::new(source, name),
            Path::new("."),
            None,
        )
    }

    /// Evaluate edited source with modules relative to its configuration path.
    /// The entry file need not exist yet (for validation and atomic saves).
    pub fn from_lua_at(source: &str, path: &Path) -> io::Result<Self> {
        let source = crate::script::ScriptSource::from_path(source, path)
            .map_err(|error| invalid(format!("{}: {error}", path.display())))?;
        let directory = source.root.clone();
        Self::from_source(source, &directory, None)
    }

    pub fn from_lua_at_unrestored(source: &str, path: &Path) -> io::Result<Self> {
        let source = crate::script::ScriptSource::from_path(source, path)
            .map_err(|error| invalid(format!("{}: {error}", path.display())))?;
        let directory = source.root.clone();
        Self::parse_source(source, &directory, None, false)
    }

    /// Validate edited configuration against the current runtime instances.
    /// Definitions supplied by Lua cannot replace a live instance.
    pub fn from_lua_at_with_instances(
        source: &str,
        path: &Path,
        previous: &Self,
    ) -> io::Result<Self> {
        let source = crate::script::ScriptSource::from_path(source, path)
            .map_err(|error| invalid(format!("{}: {error}", path.display())))?;
        let directory = source.root.clone();
        Self::from_source(source, &directory, Some(previous))
    }

    /// Validate an in-memory script against the current runtime instances.
    pub fn from_lua_with_instances(source: &str, name: &str, previous: &Self) -> io::Result<Self> {
        Self::from_source(
            crate::script::ScriptSource::new(source, name),
            Path::new("."),
            Some(previous),
        )
    }

    fn from_source(
        source: crate::script::ScriptSource,
        directory: &Path,
        previous: Option<&Self>,
    ) -> io::Result<Self> {
        Self::parse_source(source, directory, previous, true)
    }

    fn parse_source(
        source: crate::script::ScriptSource,
        directory: &Path,
        previous: Option<&Self>,
        validate: bool,
    ) -> io::Result<Self> {
        Self::evaluate_source(source, directory, previous, validate).map(|(config, _)| config)
    }

    fn evaluate_source(
        source: crate::script::ScriptSource,
        directory: &Path,
        previous: Option<&Self>,
        validate: bool,
    ) -> io::Result<(Self, u32)> {
        let name = source.entry.name.as_ref();
        let mut cost = 0;
        let mut parse = || -> Result<Self, String> {
            let (lua, value) = crate::script::load(&source, Instant::now() + CONFIGURATION_TIMEOUT)
                .map_err(|e| e.to_string())?;
            cost = lua
                .app_data_ref::<crate::script::EvaluationCost>()
                .map_or(0, |cost| cost.0);
            let root = table(value, "configuration")?;
            fields(
                &root,
                &[
                    "listeners",
                    "backends",
                    "managed_servers",
                    "templates",
                    "template_sources",
                    "service_groups",
                    "nodes",
                    "instance_database",
                    "database",
                    "software_cache",
                    "template_storage",
                    "routes",
                    "limits",
                    "authentication",
                    "forwarding",
                    "on_route",
                    "extensions",
                    "on_http",
                    "on_message",
                    "on_status",
                    "messaging",
                    "fallbacks",
                    "network",
                    "rate_limit",
                    "login_rate_limit",
                    "proxy_protocol",
                    "health_check",
                    "status_cache",
                    "server_list",
                    "tab_list",
                    "permissions",
                    "metrics",
                    "admin",
                    "maintenance",
                    "maintenance_permission",
                    "draining",
                    "translation",
                    "web",
                    "status",
                    "shutdown_timeout_ms",
                    "text",
                    "players",
                    "cluster",
                    "backups",
                ],
                "config",
            )?;
            // First, so text elsewhere in this configuration uses its theme
            // and messages. The script has run, so every `rift.plugin` call
            // is known.
            let text = text::parse(&root, plugin_messages(&lua, &source)?)?;
            let _catalog = crate::text::catalog::loading(text.clone());
            // Configuration text renders once, in the default language.
            let _rendering = crate::text::render_scope(None, None);
            let listeners = addresses(
                root.get("listeners").map_err(|e| e.to_string())?,
                "listeners",
            )?;
            let backends = backends(root.get("backends").map_err(|e| e.to_string())?)?;
            let managed_servers = managed::parse(&root, directory)?;
            let directory_option = |key: &str, default: &str| -> Result<PathBuf, String> {
                match root.raw_get::<Value>(key).map_err(|e| e.to_string())? {
                    Value::Nil => Ok(directory.join(default)),
                    value => {
                        let value = string(value, key)?;
                        if value.trim().is_empty()
                            || value.len() > 4096
                            || value.contains('\0')
                            || value.contains(['{', '}'])
                        {
                            return Err(format!(
                                "{key}: expected a nonblank directory path without NUL or placeholders"
                            ));
                        }
                        Ok(directory.join(value))
                    }
                }
            };
            let software_cache = directory_option("software_cache", DEFAULT_SOFTWARE_CACHE)?;
            let template_storage = directory_option("template_storage", DEFAULT_TEMPLATE_STORAGE)?;
            let templates = templates::parse(&root, directory, &software_cache)?;
            let template_sources = templates::parse_sources(&root)?;
            let service_groups = services::parse(&lua, &root, directory)?;
            let mut nodes = nodes::parse(&root)?;
            // On a cluster peer, every peer is a node too.
            crate::cluster::peer_nodes::add_to(&mut nodes);
            let backups = backups::parse(&root, directory, &service_groups)?;
            let instance_database = match root
                .raw_get::<Value>("instance_database")
                .map_err(|e| e.to_string())?
            {
                Value::Nil => directory.join("rift.sqlite3"),
                value => {
                    let value = string(value, "instance_database")?;
                    if value.trim().is_empty()
                        || value.len() > 4096
                        || value.contains('\0')
                        || Path::new(&value).file_name().is_none()
                    {
                        return Err(
                            "instance_database: expected a nonblank file path without NUL".into(),
                        );
                    }
                    directory.join(value)
                }
            };
            let database = database::parse(&root, directory)?;
            let routes = routes(root.get("routes").map_err(|e| e.to_string())?)?;
            let mut limits = Limits::default();
            let value: Value = root.get("limits").map_err(|e| e.to_string())?;
            if !value.is_nil() {
                let values = table(value, "limits")?;
                fields(
                    &values,
                    &[
                        "max_connections",
                        "max_connections_per_address",
                        "connect_timeout_ms",
                        "buffer_size",
                    ],
                    "limits",
                )?;
                limits.max_connections = positive_integer(
                    &values,
                    "max_connections",
                    limits.max_connections,
                    Semaphore::MAX_PERMITS,
                )?;
                limits.max_connections_per_address = positive_integer(
                    &values,
                    "max_connections_per_address",
                    limits.max_connections_per_address,
                    Semaphore::MAX_PERMITS,
                )?;
                limits.buffer_size =
                    positive_integer(&values, "buffer_size", limits.buffer_size, 16 * 1024 * 1024)?;
                limits.connect_timeout = Duration::from_millis(positive_integer(
                    &values,
                    "connect_timeout_ms",
                    5000,
                    86_400_000,
                )? as u64);
            }
            let extensions = crate::extensions::ExtensionScript::parse(&root, &source)
                .map_err(|e| e.to_string())?;
            let mut plugins = lua
                .app_data_ref::<crate::script::PersistentPlugins>()
                .map(|records| records.0.clone())
                .unwrap_or_default()
                .into_iter()
                .map(|(name, config_json)| {
                    let installed = &source.installed[&name];
                    let spec = crate::plugins::PluginSpec {
                        folder: source.root.join("plugins").join(&name),
                        config_root: source.root.clone(),
                        manifest: installed.manifest.clone()?,
                        fingerprint: installed.fingerprint.clone()?,
                        name,
                        config_json,
                        // Set below, once `authentication` is parsed.
                        online_mode: false,
                    };
                    spec.check_grants()
                        .map_err(|error| format!("plugin {}: {error}", spec.name))?;
                    Ok::<_, String>(spec)
                })
                .collect::<Result<Vec<_>, _>>()?;
            let on_route = match root
                .raw_get::<Value>("on_route")
                .map_err(|e| e.to_string())?
            {
                Value::Nil => None,
                Value::Function(_) => Some(RouteScript::new(&source)),
                _ => return Err("config.on_route: expected a function".into()),
            };
            let on_http = match root
                .raw_get::<Value>("on_http")
                .map_err(|e| e.to_string())?
            {
                Value::Nil => None,
                Value::Function(_) => Some(HttpScript::new(&source)),
                _ => return Err("config.on_http: expected a function".into()),
            };
            let connection_rate_limit = connection_rate_limit(&root)?;
            let connection_hooks = ["on_route", "on_status"]
                .into_iter()
                .any(|hook| root.raw_get::<Value>(hook).is_ok_and(|v| v.is_function()));
            // Connection hooks run a Lua VM per connection or ping, so they
            // get a rate limit unless the configuration opts out.
            let connection_rate_limit =
                connection_rate_limit.unwrap_or_else(|| connection_hooks.then(RateLimit::default));
            let on_message = match root
                .raw_get::<Value>("on_message")
                .map_err(|e| e.to_string())?
            {
                Value::Nil => None,
                Value::Function(_) => Some(MessageScript::new(&source)),
                _ => return Err("config.on_message: expected a function".into()),
            };
            let on_status = match root
                .raw_get::<Value>("on_status")
                .map_err(|e| e.to_string())?
            {
                Value::Nil => None,
                Value::Function(_) => Some(StatusScript::new(&source)),
                _ => return Err("config.on_status: expected a function".into()),
            };
            let messaging = messaging::parse(&root)?;
            let login_rate_limit = rate_limit(&root, "login_rate_limit")?;
            let proxy_protocol = proxy_protocol(&root)?;
            let health_check = options(
                &root,
                "health_check",
                &[
                    "interval_ms",
                    "timeout_ms",
                    "unhealthy_threshold",
                    "healthy_threshold",
                ],
            )?
            .map(|t| {
                Ok::<_, String>(HealthCheck {
                    interval: Duration::from_millis(integer(
                        &t,
                        "health_check",
                        "interval_ms",
                        5000,
                        86_400_000,
                    )? as u64),
                    timeout: Duration::from_millis(integer(
                        &t,
                        "health_check",
                        "timeout_ms",
                        1000,
                        86_400_000,
                    )? as u64),
                    unhealthy_threshold: integer(
                        &t,
                        "health_check",
                        "unhealthy_threshold",
                        2,
                        1000,
                    )?,
                    healthy_threshold: integer(&t, "health_check", "healthy_threshold", 1, 1000)?,
                })
            })
            .transpose()?;
            let status_cache = options(
                &root,
                "status_cache",
                &["ttl_ms", "max_entries", "max_response_bytes"],
            )?
            .map(|t| {
                Ok::<_, String>(StatusCache {
                    ttl: Duration::from_millis(integer(
                        &t,
                        "status_cache",
                        "ttl_ms",
                        1000,
                        86_400_000,
                    )? as u64),
                    max_entries: integer(&t, "status_cache", "max_entries", 1024, 65536)?,
                    max_response_bytes: integer(
                        &t,
                        "status_cache",
                        "max_response_bytes",
                        65536,
                        1024 * 1024,
                    )?,
                })
            })
            .transpose()?;
            let server_list = server_list::parse(&root, directory)?;
            let tab_list = tab_list::parse(&root)?;
            let permissions = permissions::parse(&root)?;
            let metrics = match root.get::<Value>("metrics").map_err(|e| e.to_string())? {
                Value::Nil | Value::Boolean(false) => None,
                value => Some(
                    address(&string(value, "metrics")?, "metrics").map_err(|e| e.to_string())?,
                ),
            };
            let admin = options(&root, "admin", &["listen", "token_env", "permissions"])?
                .map(|t| {
                    let listen = address(
                        &string(t.get("listen").map_err(|e| e.to_string())?, "admin.listen")?,
                        "admin.listen",
                    )
                    .map_err(|e| e.to_string())?;
                    let token_env = match t.get::<Value>("token_env").map_err(|e| e.to_string())? {
                        Value::Nil => "RIFT_ADMIN_TOKEN".to_owned(),
                        value => string(value, "admin.token_env")?,
                    };
                    let permissions = string_set(
                        t.get("permissions").map_err(|e| e.to_string())?,
                        "admin.permissions",
                    )?;
                    Ok::<_, String>(Admin {
                        listen,
                        token_env,
                        permissions,
                    })
                })
                .transpose()?;
            let maintenance = match root
                .get::<Value>("maintenance")
                .map_err(|e| e.to_string())?
            {
                Value::Nil => false,
                Value::Boolean(value) => value,
                _ => return Err("maintenance: expected a boolean".into()),
            };
            let maintenance_permission = permission_node(
                root.get("maintenance_permission")
                    .map_err(|e| e.to_string())?,
                "maintenance_permission",
            )?;
            let draining = match root.get::<Value>("draining").map_err(|e| e.to_string())? {
                Value::Nil => BTreeSet::new(),
                value => string_set(value, "draining")?,
            };
            let translation = match root
                .get::<Value>("translation")
                .map_err(|e| e.to_string())?
            {
                Value::Nil => Translation::default(),
                Value::Boolean(enabled) => Translation {
                    enabled,
                    ..Translation::default()
                },
                Value::Table(_) => {
                    let t = options(&root, "translation", &["enabled", "detect", "clients"])?
                        .expect("translation is a table");
                    Translation {
                        enabled: boolean(&t, "translation", "enabled", true)?,
                        detect: boolean(&t, "translation", "detect", true)?,
                        clients: match t.get::<Value>("clients").map_err(|e| e.to_string())? {
                            Value::Nil => ClientVersions::all(),
                            clients => client_versions(clients, "translation.clients")?,
                        },
                    }
                }
                _ => return Err("translation: expected a boolean or a table".into()),
            };
            let web = web_options(&root, directory)?;
            let status = status::parse(&root)?;
            let shutdown_timeout = Duration::from_millis(integer(
                &root,
                "config",
                "shutdown_timeout_ms",
                30000,
                86_400_000,
            )? as u64);
            let mut fallbacks = BTreeMap::new();
            if let Some(t) = options_map(&root, "fallbacks")? {
                for pair in t.pairs::<Value, Value>() {
                    let (key, value) = pair.map_err(|e| e.to_string())?;
                    let key = string(key, "fallbacks key")?;
                    let path = format!("fallbacks.{key}");
                    let list = table(value, &path)?;
                    let mut ordered = BTreeMap::new();
                    for pair in list.pairs::<Value, Value>() {
                        let (index, value) = pair.map_err(|e| e.to_string())?;
                        let Value::Integer(index) = index else {
                            return Err(format!("{path}: expected a dense array"));
                        };
                        ordered.insert(index, string(value, &path)?);
                    }
                    if ordered.is_empty()
                        || ordered.len() > 16
                        || ordered.keys().copied().ne(1..=ordered.len() as i64)
                    {
                        return Err(format!(
                            "{path}: expected a dense array of 1..=16 backend names"
                        ));
                    }
                    fallbacks.insert(key, ordered.into_values().collect());
                }
            }
            let network = network(&root)?;
            let authentication = authentication(&root)?;
            let record_ip = match options(&root, "players", &["record_ip"])? {
                Some(values) => boolean(&values, "players", "record_ip", true)?,
                None => true,
            };
            for plugin in &mut plugins {
                plugin.online_mode = authentication.online_mode;
            }
            let forwarding = forwarding(&root)?;
            let cluster = cluster::parse(&root)?;
            Ok(Self {
                listeners,
                backends,
                managed_servers,
                templates,
                template_sources,
                service_groups,
                instances: BTreeMap::new(),
                moved_servers: BTreeMap::new(),
                nodes,
                instance_database,
                database,
                software_cache,
                template_storage,
                routes,
                limits,
                authentication,
                forwarding,
                on_route,
                extensions,
                plugins,
                on_http,
                on_message,
                on_status,
                messaging,
                fallbacks,
                network,
                rate_limit: connection_rate_limit,
                login_rate_limit,
                proxy_protocol,
                health_check,
                status_cache,
                server_list,
                tab_list,
                permissions,
                metrics,
                admin,
                maintenance,
                maintenance_permission,
                draining,
                translation,
                web,
                status,
                shutdown_timeout,
                text,
                record_ip,
                cluster,
                backups,
            })
        };
        let mut config = parse().map_err(|error| invalid(format!("{name}: {error}")))?;
        if let Some(previous) = previous {
            services::restore_moved(&mut config, &previous.moved_servers)
                .map_err(|error| invalid(format!("{name}: {error}")))?;
            services::restore_instances(&mut config, previous)
                .map_err(|error| invalid(format!("{name}: {error}")))?;
        }
        if validate {
            config
                .validate()
                .map_err(|error| invalid(format!("{name}: {error}")))?;
        }
        Ok((config, cost))
    }

    /// Where the instance database lives: the SQLite file
    /// `instance_database`, or the server database of `database`.
    pub fn database_location(&self) -> crate::database::Location {
        match &self.database {
            Some(server) => crate::database::Location::Server(server.clone()),
            None => crate::database::Location::Sqlite(self.instance_database.clone()),
        }
    }

    /// What a cluster refuses: servers on `local`, the host of the proxy
    /// that runs them. Every peer starts the same configuration, so a local
    /// server would run once per peer; in a cluster each peer is a node
    /// named after itself instead, and servers and groups select nodes
    /// (docs/clustering.md, "Servers on the peers' own hosts").
    pub fn check_cluster_placement(&self) -> io::Result<()> {
        for (name, server) in &self.managed_servers {
            if server.node.is_none() && !self.instances.contains_key(name) {
                return Err(invalid(format!(
                    "managed_servers.{name}: a cluster runs no server on {LOCAL_NODE:?}; give it a node (each peer is a node named after itself)"
                )));
            }
        }
        for (name, group) in &self.service_groups {
            if group.nodes.is_none() {
                return Err(invalid(format!(
                    "service_groups.{name}: a cluster runs no instance on {LOCAL_NODE:?}; set nodes (each peer is a node named after itself)"
                )));
            }
        }
        if let Some((name, _)) = self
            .instances
            .iter()
            .find(|(_, instance)| instance.node.is_none())
        {
            return Err(invalid(format!(
                "instances.{name}: runs on {LOCAL_NODE:?}, which a cluster refuses; `rift cluster init` moves such instances to the initializing peer"
            )));
        }
        Ok(())
    }

    /// Whether authenticated sessions run player hooks: with extensions, or
    /// with persistent plugins once players have a verified identity.
    pub fn player_hooks(&self) -> bool {
        self.extensions.is_some() || (!self.plugins.is_empty() && self.authentication.online_mode)
    }

    pub fn validate(&self) -> io::Result<()> {
        if self.cluster.is_some() && self.database.is_some() {
            return Err(invalid(
                "cluster: a cluster replicates its own SQLite state; database.backend = \"postgres\" or \"mariadb\" cannot be combined with it",
            ));
        }
        // A cluster peer has a cluster.toml, which names it before the
        // configuration is evaluated.
        if crate::cluster::settings::local_peer().is_some()
            && !crate::cluster::settings::placement_reported()
        {
            self.check_cluster_placement()?;
        }
        let path = self.instance_database.as_os_str().as_encoded_bytes();
        if path.is_empty()
            || path.len() > 4096
            || path.contains(&0)
            || path.iter().all(u8::is_ascii_whitespace)
        {
            return Err(invalid(
                "instance_database: expected a nonblank file path without NUL",
            ));
        }
        let database = managed::canonicalize_existing(&self.instance_database)?;
        for (name, server) in &self.managed_servers {
            if !self.instances.contains_key(name) || server.node.is_some() {
                continue;
            }
            let directory = managed::canonicalize_existing(&server.directory)?;
            if database.starts_with(&directory) || directory.starts_with(&database) {
                return Err(invalid(format!(
                    "instance_database: overlaps managed_servers.{name}.directory"
                )));
            }
        }
        nodes::validate(self).map_err(invalid)?;
        services::validate(self).map_err(invalid)?;
        managed::validate(&self.managed_servers, &self.backends, &self.nodes).map_err(invalid)?;
        // Secrets are removed from every child anyway; naming one is a mistake
        // worth reporting rather than a silently ignored grant.
        let secrets = self.secret_variables();
        let definitions = self
            .managed_servers
            .iter()
            .map(|(name, server)| (format!("managed_servers.{name}"), server))
            .chain(
                self.service_groups
                    .iter()
                    .map(|(name, group)| (format!("service_groups.{name}"), &group.server)),
            );
        for (path, server) in definitions {
            if let Some(grants) = &server.messaging {
                let listening = self
                    .messaging
                    .as_ref()
                    .is_some_and(|messaging| messaging.listen.is_some());
                if !listening {
                    return Err(invalid(format!(
                        "{path}.messaging: instance logins need messaging.listen with a certificate"
                    )));
                }
                let max = self.messaging.as_ref().map_or(256, |m| m.max_subject_bytes);
                for pattern in grants.publish.iter().chain(&grants.subscribe) {
                    messaging::pattern_valid(pattern, max)
                        .map_err(|error| invalid(format!("{path}.messaging: {error}")))?;
                }
            }
            for name in server.environment.inherit.iter().flatten() {
                if let Some((field, _)) = secrets.iter().find(|(_, variable)| variable == name) {
                    return Err(invalid(format!(
                        "{path}.inherit_env: {name} holds Rift's own secret ({field}) and is never passed to servers"
                    )));
                }
            }
        }
        templates::validate(self).map_err(invalid)?;
        self.validate_status().map_err(invalid)?;
        if let Some(extensions) = &self.extensions {
            if !self.authentication.online_mode {
                return Err(invalid("extensions requires authentication.online_mode"));
            }
            if extensions.legacy_grants().is_some() {
                return Err(invalid(
                    "extensions.permissions was removed: grant nodes with rift.permissions.user(uuid):set(node, true) in an extensions callback, with extensions.groups, or in the dashboard. Rift copies these grants into the permission store once when it starts (see docs/permissions.md); then delete the field",
                ));
            }
            permissions::validate_groups(extensions.config_groups(), &self.permissions.limits)
                .map_err(invalid)?;
            for (backend, capacity) in &extensions.queues {
                if !(1..=100_000).contains(capacity) {
                    return Err(invalid("extensions.queues: capacity must be 1..=100000"));
                }
                if !self.is_destination(backend) {
                    return Err(invalid("extensions.queues: unknown backend"));
                }
            }
        }
        if let Some(messaging) = &self.messaging {
            // Node agents and instance logins are identities the listener
            // serves without a configured principal.
            let logins = self
                .managed_servers
                .values()
                .chain(self.service_groups.values().map(|group| &group.server))
                .any(|server| server.messaging.is_some());
            // A peer's own node logs in to nothing.
            let agents = self.nodes.values().any(|node| !node.peer);
            messaging
                .validate_with_nodes(agents || logins)
                .map_err(invalid)?;
        }
        if self.server_list.is_some() && self.status_cache.is_some() {
            return Err(invalid(
                "server_list: Rift answers status itself; remove status_cache, which only caches backend responses",
            ));
        }
        let subscriptions = self
            .messaging
            .as_ref()
            .is_some_and(|config| !config.subscriptions.is_empty());
        if self.on_message.is_some() != subscriptions {
            return Err(invalid(
                "on_message and messaging.subscriptions must be configured together",
            ));
        }
        if self.authentication.online_mode != self.forwarding.is_some() {
            return Err(invalid(
                "authentication.online_mode and forwarding.mode must be enabled together",
            ));
        }
        if self.authentication.timeout < Duration::from_millis(1)
            || self.authentication.timeout > Duration::from_secs(60)
        {
            return Err(invalid("authentication.timeout_ms: expected 1..=60000"));
        }
        if let Some(secret_env) = self
            .forwarding
            .as_ref()
            .and_then(|forwarding| forwarding.secret_env.as_ref())
        {
            let mut bytes = secret_env.bytes();
            if !bytes
                .next()
                .is_some_and(|b| b.is_ascii_alphabetic() || b == b'_')
                || !bytes.all(|b| b.is_ascii_alphanumeric() || b == b'_')
            {
                return Err(invalid(
                    "forwarding.secret_env: expected an environment variable name such as RIFT_FORWARDING_SECRET",
                ));
            }
        }
        for (path, empty, blank_name) in [
            (
                "listeners",
                self.listeners.is_empty(),
                self.listeners.keys().any(|name| name.trim().is_empty()),
            ),
            (
                "backends",
                self.backends.is_empty() && self.service_groups.is_empty(),
                self.backends.keys().any(|name| name.trim().is_empty()),
            ),
        ] {
            if empty {
                return Err(invalid(format!("{path}: must not be empty")));
            }
            if blank_name {
                return Err(invalid(format!("{path}: names must not be empty")));
            }
        }
        if self.network.bungeecord {
            let mut names = BTreeSet::new();
            for name in self.backends.keys().chain(self.service_groups.keys()) {
                if !names.insert(name.to_ascii_lowercase()) {
                    return Err(invalid(
                        "network.bungeecord: backend names must be unique ignoring ASCII case",
                    ));
                }
            }
        }
        for name in &self.draining {
            if !self.backends.contains_key(name) {
                return Err(invalid(format!("draining: unknown backend {name:?}")));
            }
        }
        for (path, limits) in [
            ("rate_limit", self.rate_limit),
            ("login_rate_limit", self.login_rate_limit),
        ] {
            if let Some(limits) = limits {
                for (field, value) in [
                    ("per_ip_per_second", limits.per_ip_per_second),
                    ("per_ip_burst", limits.per_ip_burst),
                    ("global_per_second", limits.global_per_second),
                    ("global_burst", limits.global_burst),
                    ("max_ips", limits.max_ips),
                ] {
                    if !(1..=1_000_000).contains(&value) {
                        return Err(invalid(format!(
                            "{path}.{field}: expected an integer in 1..=1000000"
                        )));
                    }
                }
            }
        }
        if let Some(admin) = &self.admin {
            if !admin.listen.ip().is_loopback() {
                return Err(invalid(
                    "admin.listen: use a loopback IP address (127.0.0.1 or ::1)",
                ));
            }
            let mut bytes = admin.token_env.bytes();
            if !bytes
                .next()
                .is_some_and(|b| b.is_ascii_alphabetic() || b == b'_')
                || !bytes.all(|b| b.is_ascii_alphanumeric() || b == b'_')
            {
                return Err(invalid(
                    "admin.token_env: expected an environment variable name such as RIFT_ADMIN_TOKEN",
                ));
            }
            if admin.permissions.is_empty() {
                return Err(invalid(
                    "admin.permissions: explicitly grant at least one permission",
                ));
            }
            for permission in &admin.permissions {
                if !ADMIN_PERMISSIONS.contains(&permission.as_str()) {
                    return Err(invalid(format!(
                        "admin.permissions: unknown permission {permission:?} (expected {})",
                        ADMIN_PERMISSIONS.join(", ")
                    )));
                }
            }
            for (name, listen) in &self.listeners {
                if addresses_overlap(admin.listen, *listen) {
                    return Err(invalid(format!(
                        "admin.listen: address conflicts with listeners.{name}; choose another port"
                    )));
                }
            }
            for (name, listen) in [
                ("metrics", self.metrics),
                ("web.listen", self.web.as_ref().map(|web| web.listen)),
                (
                    "status.listen",
                    self.status.as_ref().map(|status| status.listen),
                ),
            ] {
                if listen.is_some_and(|listen| addresses_overlap(admin.listen, listen)) {
                    return Err(invalid(format!(
                        "admin.listen: address conflicts with {name}; choose another port"
                    )));
                }
            }
            for (name, backend) in &self.backends {
                if service_backend_loop(admin.listen, backend) {
                    return Err(invalid(format!(
                        "admin.listen and backends.{name} must not point to the same socket"
                    )));
                }
            }
        }
        for (label, names) in [
            ("network.initial", &self.network.initial),
            ("network.hubs", &self.network.hubs),
        ] {
            let mut seen = std::collections::HashSet::new();
            if names.len() > 16 {
                return Err(invalid(format!("{label}: at most 16 backend names")));
            }
            for name in names {
                if !self.is_destination(name) || !seen.insert(name) {
                    return Err(invalid(format!(
                        "{label}: unknown or duplicate backend {name:?}"
                    )));
                }
            }
        }
        if let Some(crate::tab_list::TabList {
            players: crate::tab_list::Players::Groups(Some(groups)),
            ..
        }) = &self.tab_list
        {
            for group in groups {
                if !self.service_groups.contains_key(group) {
                    return Err(invalid(format!(
                        "tab_list.groups: unknown service group {group:?}"
                    )));
                }
            }
        }
        for (backend, access) in &self.network.access {
            if !self.is_destination(backend) {
                return Err(invalid(format!(
                    "network.access.{backend}: unknown backend"
                )));
            }
            for (label, names) in [
                ("allow", access.allow.as_deref().unwrap_or_default()),
                ("deny", access.deny.as_slice()),
            ] {
                let mut seen = std::collections::HashSet::new();
                for name in names {
                    if !crate::players::valid_username(name)
                        || !seen.insert(name.to_ascii_lowercase())
                    {
                        return Err(invalid(format!(
                            "network.access.{backend}.{label}: invalid or duplicate player name {name:?}"
                        )));
                    }
                }
            }
            let mut seen = std::collections::HashSet::new();
            for group in &access.groups {
                if !rift_permissions::subject::valid_name(group) || !seen.insert(group) {
                    return Err(invalid(format!(
                        "network.access.{backend}.groups: invalid or duplicate group name {group:?}"
                    )));
                }
            }
        }
        for (name, targets) in &self.fallbacks {
            if !self.is_destination(name) {
                return Err(invalid(format!("fallbacks.{name}: unknown backend")));
            }
            let mut seen = std::collections::HashSet::new();
            for target in targets {
                if !self.is_destination(target) || target == name || !seen.insert(target) {
                    return Err(invalid(format!(
                        "fallbacks.{name}: unknown, duplicate or self backend {target:?}"
                    )));
                }
            }
        }
        // Lists are deliberately flat: fallback targets' own lists are not followed.
        if let Some(web) = &self.web {
            if web.tls == Some(WebTls::Messaging)
                && self
                    .messaging
                    .as_ref()
                    .is_none_or(|m| m.certificate.is_none() || m.private_key.is_none())
            {
                return Err(invalid(
                    "web.tls = true uses the messaging certificate; configure messaging.certificate and private_key, or give web.tls = { certificate = ..., private_key = ... }",
                ));
            }
            if web.operators.len() > 128 {
                return Err(invalid("web.operators: at most 128 operators"));
            }
            let mut tokens = BTreeSet::new();
            if let Some(token) = &web.token {
                tokens.insert(token.as_str());
            }
            let mut variables = BTreeSet::new();
            if let Some(variable) = &web.token_env {
                if web.token.is_some() {
                    return Err(invalid("web: set only one of token and token_env"));
                }
                if !environment_name(variable) {
                    return Err(invalid(
                        "web.token_env: expected an environment variable name such as RIFT_WEB_TOKEN",
                    ));
                }
                variables.insert(variable);
            }
            for (name, operator) in &web.operators {
                if !services::safe_name(name) || RESERVED_OPERATOR_NAMES.contains(&name.as_str()) {
                    return Err(invalid(format!(
                        "web.operators: invalid or reserved operator name {name:?}; use up to 128 ASCII letters, digits, underscores or hyphens"
                    )));
                }
                let path = format!("web.operators.{name}");
                match (&operator.token, &operator.token_env) {
                    (Some(token), None) => {
                        if !web_token_usable(token) || !tokens.insert(token) {
                            return Err(invalid(format!(
                                "{path}.token: expected a unique secret of 16..=4096 printable bytes"
                            )));
                        }
                    }
                    (None, Some(variable)) => {
                        if !environment_name(variable) || !variables.insert(variable) {
                            return Err(invalid(format!(
                                "{path}.token_env: expected an environment variable name no other web token uses, such as RIFT_WEB_TOKEN_STAFF"
                            )));
                        }
                    }
                    _ => {
                        return Err(invalid(format!(
                            "{path}: set exactly one of token and token_env"
                        )));
                    }
                }
                if let Some(permission) = operator
                    .permissions
                    .iter()
                    .find(|p| !WEB_PERMISSIONS.contains(&p.as_str()))
                {
                    return Err(invalid(format!(
                        "{path}.permissions: unknown permission {permission:?}; expected {}",
                        WEB_PERMISSIONS.join(", ")
                    )));
                }
                if let Some(groups) = &operator.groups {
                    if groups.len() > 128 {
                        return Err(invalid(format!("{path}.groups: at most 128 scopes")));
                    }
                    if operator
                        .permissions
                        .iter()
                        .any(|p| UNSCOPED_WEB_PERMISSIONS.contains(&p.as_str()))
                    {
                        return Err(invalid(format!(
                            "{path}: cluster, config, deploy, extensions, plugins and perms require unrestricted group access"
                        )));
                    }
                }
            }
            if let Some(token) = &web.token {
                if !web_token_usable(token) {
                    return Err(invalid(
                        "web.token: expected 16..=4096 printable ASCII bytes without whitespace",
                    ));
                }
            } else if !web.has_token() && web.operators.is_empty() && !web.listen.ip().is_loopback()
            {
                return Err(invalid(
                    "web.token: required when web.listen is not loopback (or web.token_env)",
                ));
            }
        }
        for (name, listen) in &self.listeners {
            if !self.routes.contains_key(name) {
                return Err(invalid(format!(
                    "routes: missing route for listener {name:?}"
                )));
            }
            for (other_name, other) in self.listeners.range(..name.clone()) {
                if addresses_overlap(*listen, *other) {
                    return Err(invalid(format!(
                        "listeners.{name}: duplicate address {listen} (also listeners.{other_name})"
                    )));
                }
            }
            // Check every backend against every listener, including cross-listener loops.
            for (backend_name, backend) in &self.backends {
                if backend.check_loop(*listen).is_err() {
                    return Err(invalid(format!(
                        "listeners.{name} and backends.{backend_name} must not point to the same socket"
                    )));
                }
            }
        }
        if let Some(name) = self
            .proxy_protocol
            .iter()
            .flat_map(|proxy| proxy.listeners.iter().flatten())
            .find(|name| !self.listeners.contains_key(*name))
        {
            return Err(invalid(format!(
                "proxy_protocol.listeners: unknown listener {name:?}"
            )));
        }
        for listener in self.routes.keys() {
            if !self.listeners.contains_key(listener) {
                return Err(invalid(format!(
                    "routes.{listener}: unknown listener {listener:?}"
                )));
            }
            self.mode(listener)?;
        }
        let services = [
            ("metrics", self.metrics),
            ("web.listen", self.web.as_ref().map(|web| web.listen)),
            (
                "status.listen",
                self.status.as_ref().map(|status| status.listen),
            ),
        ];
        for (index, (name, listen)) in services.iter().enumerate() {
            let Some(listen) = listen else { continue };
            for (listener_name, other) in &self.listeners {
                if addresses_overlap(*listen, *other) {
                    return Err(invalid(format!(
                        "{name}: duplicate address {listen} (also listeners.{listener_name})"
                    )));
                }
            }
            for (other_name, other) in &services[..index] {
                if other.is_some_and(|other| addresses_overlap(*listen, other)) {
                    return Err(invalid(format!(
                        "{name}: duplicate address {listen} (also {other_name})"
                    )));
                }
            }
            for (backend_name, backend) in &self.backends {
                if service_backend_loop(*listen, backend) {
                    return Err(invalid(format!(
                        "{name} and backends.{backend_name} must not point to the same socket"
                    )));
                }
            }
        }
        Ok(())
    }

    /// Apply the same rule to initial login, commands and failure recovery.
    /// Unknown destinations are never permitted, even with no access entry.
    pub fn can_access(&self, backend: &str, username: &str, subject: &dyn AccessSubject) -> bool {
        self.is_destination(backend)
            && self
                .network
                .access
                .get(backend)
                .is_none_or(|access| access.permits(username, subject))
            && self.instances.get(backend).is_none_or(|instance| {
                self.network
                    .access
                    .get(&instance.group)
                    .is_none_or(|access| access.permits(username, subject))
            })
    }

    /// Whether a player may use `/server` at all.
    pub fn can_use_server_command(&self, subject: &dyn AccessSubject) -> bool {
        self.network
            .server_permission
            .as_deref()
            .is_none_or(|node| subject.holds(node))
    }

    /// Whether a player may transfer another player with `/server <server> <player>`.
    pub fn can_transfer_others(&self, subject: &dyn AccessSubject) -> bool {
        subject.holds(SERVER_OTHERS_PERMISSION)
    }

    /// The client versions translated for backend `name`: its own setting,
    /// its service group's, or the proxy-wide `translation.clients`.
    pub fn client_versions(&self, name: &str) -> &ClientVersions {
        self.backends
            .get(name)
            .and_then(Backend::clients)
            .or_else(|| {
                let group = &self.instances.get(name)?.group;
                self.service_groups.get(group)?.translation.as_ref()
            })
            .unwrap_or(&self.translation.clients)
    }

    pub fn mode(&self, listener: &str) -> io::Result<Mode> {
        let backend = |name: &str| {
            self.backends
                .get(name)
                .cloned()
                .or_else(|| {
                    self.service_groups.get(name).and_then(|group| {
                        Backend::parse(&format!("127.0.0.1:{}", group.port_start)).ok()
                    })
                })
                .ok_or_else(|| invalid(format!("routes.{listener}: unknown backend {name:?}")))
        };
        match &self.routes[listener] {
            Route::Direct(name) => Ok(Mode::Direct(backend(name)?)),
            Route::Hostnames(patterns) => {
                let mut routes = Routes::default();
                for (pattern, name) in patterns {
                    routes
                        .add_pattern(pattern, backend(name)?)
                        .map_err(|error| invalid(format!("routes.{listener}: {error}")))?;
                }
                Ok(Mode::Routed(routes))
            }
        }
    }
}

fn authentication(root: &Table) -> Result<Authentication, String> {
    let Some(values) = options(
        root,
        "authentication",
        &["online_mode", "timeout_ms", "signed_chat"],
    )?
    else {
        return Ok(Authentication::default());
    };
    Ok(Authentication {
        online_mode: boolean(&values, "authentication", "online_mode", false)?,
        timeout: Duration::from_millis(integer(
            &values,
            "authentication",
            "timeout_ms",
            10_000,
            60_000,
        )? as u64),
        signed_chat: boolean(&values, "authentication", "signed_chat", true)?,
    })
}

fn forwarding(root: &Table) -> Result<Option<Forwarding>, String> {
    let Some(values) = options(root, "forwarding", &["mode", "secret_env"])? else {
        return Ok(None);
    };
    let mode = string(
        values.get("mode").map_err(|e| e.to_string())?,
        "forwarding.mode",
    )?;
    let mode = ForwardingMode::parse(&mode).ok_or(
        "forwarding.mode: expected 'velocity', 'bungeecord' or 'bungeeguard' (omit forwarding to disable)",
    )?;
    let secret_env = match values
        .get::<Value>("secret_env")
        .map_err(|e| e.to_string())?
    {
        Value::Nil if mode == ForwardingMode::BungeeCord => None,
        Value::Nil => Some("RIFT_FORWARDING_SECRET".into()),
        _ if mode == ForwardingMode::BungeeCord => {
            return Err(
                "forwarding.secret_env: 'bungeecord' forwarding has no secret; use 'bungeeguard' for a token".into(),
            );
        }
        value => Some(string(value, "forwarding.secret_env")?),
    };
    Ok(Some(Forwarding { mode, secret_env }))
}

fn network(root: &Table) -> Result<Network, String> {
    let Some(values) = options(
        root,
        "network",
        &[
            "bungeecord",
            "initial",
            "hubs",
            "access",
            "server_permission",
            "on_kick",
        ],
    )?
    else {
        return Ok(Network::default());
    };
    let mut network = Network {
        bungeecord: boolean(&values, "network", "bungeecord", false)?,
        on_kick: match values.get::<Value>("on_kick").map_err(|e| e.to_string())? {
            Value::Nil => OnKick::Hub,
            Value::String(value) if value.as_bytes() == b"hub" => OnKick::Hub,
            Value::String(value) if value.as_bytes() == b"disconnect" => OnKick::Disconnect,
            _ => return Err("network.on_kick: expected 'hub' or 'disconnect'".into()),
        },
        ..Network::default()
    };
    for (key, destination) in [
        ("initial", &mut network.initial),
        ("hubs", &mut network.hubs),
    ] {
        let value: Value = values.get(key).map_err(|e| e.to_string())?;
        if !value.is_nil() {
            *destination = string_list(value, &format!("network.{key}"), 16)?;
        }
    }
    if let Some(entries) = options_map(&values, "access")? {
        for pair in entries.pairs::<Value, Value>() {
            let (backend, value) = pair.map_err(|e| e.to_string())?;
            let backend = string(backend, "network.access key")?;
            let path = format!("network.access.{backend}");
            let rule = table(value, &path)?;
            fields(&rule, &["allow", "deny", "groups", "permission"], &path)?;
            let allow: Value = rule.get("allow").map_err(|e| e.to_string())?;
            let deny: Value = rule.get("deny").map_err(|e| e.to_string())?;
            let groups: Value = rule.get("groups").map_err(|e| e.to_string())?;
            let permission: Value = rule.get("permission").map_err(|e| e.to_string())?;
            network.access.insert(
                backend,
                ServerAccess {
                    allow: if allow.is_nil() {
                        None
                    } else {
                        Some(string_list(allow, &format!("{path}.allow"), 65536)?)
                    },
                    deny: if deny.is_nil() {
                        Vec::new()
                    } else {
                        string_list(deny, &format!("{path}.deny"), 65536)?
                    },
                    groups: if groups.is_nil() {
                        Vec::new()
                    } else {
                        string_list(groups, &format!("{path}.groups"), 64)?
                            .into_iter()
                            .map(|group| group.to_ascii_lowercase())
                            .collect()
                    },
                    permission: permission_node(permission, &format!("{path}.permission"))?,
                },
            );
        }
    }
    let permission: Value = values.get("server_permission").map_err(|e| e.to_string())?;
    network.server_permission = permission_node(permission, "network.server_permission")?;
    Ok(network)
}

/// An optional exact permission node, lowercased as the store does.
fn permission_node(value: Value, path: &str) -> Result<Option<String>, String> {
    if value.is_nil() {
        return Ok(None);
    }
    let node = string(value, path)?.to_ascii_lowercase();
    if !rift_permissions::node::valid_node(&node) || node.ends_with('*') {
        return Err(format!(
            "{path}: expected a permission node such as \"rift.server.vip\" (no wildcard)"
        ));
    }
    Ok(Some(node))
}

fn string_list(value: Value, path: &str, maximum: usize) -> Result<Vec<String>, String> {
    let mut ordered = BTreeMap::new();
    for pair in table(value, path)?.pairs::<Value, Value>() {
        let (index, value) = pair.map_err(|e| e.to_string())?;
        let Value::Integer(index) = index else {
            return Err(format!("{path}: expected a dense array"));
        };
        ordered.insert(index, string(value, path)?);
    }
    if ordered.len() > maximum || ordered.keys().copied().ne(1..=ordered.len() as i64) {
        return Err(format!(
            "{path}: expected a dense array of at most {maximum} strings"
        ));
    }
    Ok(ordered.into_values().collect())
}

/// Port zero requests an independently assigned port, so it never overlaps.
fn addresses_overlap(a: SocketAddr, b: SocketAddr) -> bool {
    if a.port() == 0 || a.port() != b.port() {
        return false;
    }
    let a = a.ip().to_canonical();
    let b = b.ip().to_canonical();
    a == b
        || (a.is_ipv4() == b.is_ipv4() && (a.is_unspecified() || b.is_unspecified()))
        // Tokio's IPv6 wildcard may also accept IPv4 on dual-stack systems.
        || (a.is_ipv6() && a.is_unspecified())
        || (b.is_ipv6() && b.is_unspecified())
}

fn service_backend_loop(listen: SocketAddr, backend: &Backend) -> bool {
    if let Ok(target) = backend.address().parse::<SocketAddr>() {
        return addresses_overlap(listen, target);
    }
    // Reject the standard loopback DNS name without resolving arbitrary hosts
    // during configuration evaluation. Runtime loop checks still guard DNS.
    let Some((host, port)) = backend.address().rsplit_once(':') else {
        return false;
    };
    listen.port() != 0
        && port.parse::<u16>().ok() == Some(listen.port())
        && host.trim_end_matches('.').eq_ignore_ascii_case("localhost")
        && (listen.ip().is_loopback() || listen.ip().is_unspecified())
}

fn service_options(root: &Table, key: &str, allowed: &[&str]) -> Result<Option<Table>, String> {
    match root.raw_get::<Value>(key).map_err(|e| e.to_string())? {
        Value::Nil | Value::Boolean(false) => Ok(None),
        value => {
            let values = table(value, key)?;
            fields(&values, allowed, key)?;
            Ok(Some(values))
        }
    }
}

fn boolean(table: &Table, path: &str, key: &str, default: bool) -> Result<bool, String> {
    match table.raw_get::<Value>(key).map_err(|e| e.to_string())? {
        Value::Nil => Ok(default),
        Value::Boolean(value) => Ok(value),
        _ => Err(format!("{path}.{key}: expected a boolean")),
    }
}

fn service_listen(table: &Table, path: &str, default: SocketAddr) -> Result<SocketAddr, String> {
    match table
        .raw_get::<Value>("listen")
        .map_err(|e| e.to_string())?
    {
        Value::Nil => Ok(default),
        value => {
            let path = format!("{path}.listen");
            address(&string(value, &path)?, &path).map_err(|error| error.to_string())
        }
    }
}

fn web_options(root: &Table, base: &Path) -> Result<Option<WebConfig>, String> {
    let Some(table) = service_options(
        root,
        "web",
        &[
            "enabled",
            "listen",
            "token",
            "token_env",
            "api",
            "ui",
            "operators",
            "records_directory",
            "tls",
        ],
    )?
    else {
        return Ok(None);
    };
    let enabled = boolean(&table, "web", "enabled", true)?;
    let token = match table.raw_get::<Value>("token").map_err(|e| e.to_string())? {
        Value::Nil => None,
        value => Some(string(value, "web.token")?),
    };
    let optional = |table: &Table, key: &str, path: &str| -> Result<Option<String>, String> {
        match table.raw_get::<Value>(key).map_err(|e| e.to_string())? {
            Value::Nil => Ok(None),
            value => string(value, &format!("{path}.{key}")).map(Some),
        }
    };
    let token_env = optional(&table, "token_env", "web")?;
    // Names, credentials and grants are checked by `Config::validate`.
    let mut operators = BTreeMap::new();
    if let Some(values) = options_map(&table, "operators")? {
        for pair in values.pairs::<Value, Value>() {
            let (name, value) = pair.map_err(|e| e.to_string())?;
            let name = string(name, "web.operators key")?;
            let path = format!("web.operators.{name}");
            let value = self::table(value, &path)?;
            fields(
                &value,
                &["token", "token_env", "permissions", "groups"],
                &path,
            )?;
            let token = optional(&value, "token", &path)?;
            let token_env = optional(&value, "token_env", &path)?;
            let permissions = string_set(
                value.raw_get("permissions").map_err(|e| e.to_string())?,
                &format!("{path}.permissions"),
            )?;
            let groups = match value
                .raw_get::<Value>("groups")
                .map_err(|e| e.to_string())?
            {
                Value::Nil => None,
                value => Some(string_set(value, &format!("{path}.groups"))?),
            };
            operators.insert(
                name,
                WebOperator {
                    token,
                    token_env,
                    permissions,
                    groups,
                },
            );
        }
    }
    let config = WebConfig {
        listen: service_listen(&table, "web", WebConfig::default().listen)?,
        token,
        token_env,
        api: boolean(&table, "web", "api", true)?,
        ui: boolean(&table, "web", "ui", true)?,
        operators,
        records_directory: match table
            .raw_get::<Value>("records_directory")
            .map_err(|e| e.to_string())?
        {
            Value::Nil => None,
            value => {
                let value = string(value, "web.records_directory")?;
                if value.trim().is_empty()
                    || value.len() > 4096
                    || value.chars().any(char::is_control)
                {
                    return Err("web.records_directory: invalid path".into());
                }
                Some(base.join(value))
            }
        },
        tls: web_tls(&table)?,
    };
    Ok(enabled.then_some(config))
}

/// `web.tls = true` (the messaging certificate), `false`, or
/// `{ certificate = "...", private_key = "..." }`.
fn web_tls(web: &Table) -> Result<Option<WebTls>, String> {
    match web.raw_get::<Value>("tls").map_err(|e| e.to_string())? {
        Value::Nil | Value::Boolean(false) => Ok(None),
        Value::Boolean(true) => Ok(Some(WebTls::Messaging)),
        Value::Table(files) => {
            fields(&files, &["certificate", "private_key"], "web.tls")?;
            let path = |key: &str| -> Result<std::path::PathBuf, String> {
                let path = format!("web.tls.{key}");
                match files.raw_get::<Value>(key).map_err(|e| e.to_string())? {
                    Value::Nil => Err(format!(
                        "{path}: required; or set web.tls = true to use the messaging certificate"
                    )),
                    value => {
                        let value = string(value, &path)?;
                        if value.trim().is_empty()
                            || value.len() > 4096
                            || value.chars().any(char::is_control)
                        {
                            return Err(format!("{path}: invalid path"));
                        }
                        Ok(value.into())
                    }
                }
            };
            Ok(Some(WebTls::Files {
                certificate: path("certificate")?,
                private_key: path("private_key")?,
            }))
        }
        _ => Err(
            "web.tls: expected true, false or { certificate = \"...\", private_key = \"...\" }"
                .into(),
        ),
    }
}

fn routes(value: Value) -> Result<BTreeMap<String, Route>, String> {
    let mut routes = BTreeMap::new();
    for pair in table(value, "routes")?.pairs::<Value, Value>() {
        let (key, value) = pair.map_err(|e| e.to_string())?;
        let key = string(key, "routes key")?;
        if key.trim().is_empty() {
            return Err("routes: names must not be empty".into());
        }
        let path = format!("routes.{key}");
        let route = match value {
            Value::Table(_) => Route::Hostnames(strings(value, &path)?),
            _ => Route::Direct(string(value, &path)?),
        };
        routes.insert(key, route);
    }
    if routes.is_empty() {
        return Err("routes: must not be empty".into());
    }
    Ok(routes)
}

fn invalid(message: impl Into<String>) -> io::Error {
    // Script-created diagnostics may be much larger than the source text.
    // Keep errors safe to return through HTTP and to print in server logs.
    let message = message.into();
    io::Error::new(
        io::ErrorKind::InvalidInput,
        message.chars().take(2048).collect::<String>(),
    )
}

fn string_set(value: Value, path: &str) -> Result<BTreeSet<String>, String> {
    let mut ordered = BTreeMap::new();
    for pair in table(value, path)?.pairs::<Value, Value>() {
        let (index, value) = pair.map_err(|e| e.to_string())?;
        let Value::Integer(index) = index else {
            return Err(format!("{path}: expected a dense array of distinct names"));
        };
        ordered.insert(index, string(value, path)?);
    }
    if ordered.keys().copied().ne(1..=ordered.len() as i64) {
        return Err(format!("{path}: expected a dense array of distinct names"));
    }
    let mut result = BTreeSet::new();
    for name in ordered.into_values() {
        if !result.insert(name.clone()) {
            return Err(format!("{path}: duplicate name {name:?}"));
        }
    }
    Ok(result)
}

fn proxy_protocol(root: &Table) -> Result<Option<ProxyProtocol>, String> {
    let Some(t) = options(root, "proxy_protocol", &["listeners", "trusted_proxies"])? else {
        return Ok(None);
    };
    let listeners = match t.raw_get::<Value>("listeners").map_err(|e| e.to_string())? {
        Value::Nil => None,
        value => Some(string_set(value, "proxy_protocol.listeners")?)
            .filter(|names| !names.is_empty())
            .map(Some)
            .ok_or(
                "proxy_protocol.listeners: must not be empty; omit it to cover every listener",
            )?,
    };
    let path = "proxy_protocol.trusted_proxies";
    let trusted_proxies = match t
        .raw_get::<Value>("trusted_proxies")
        .map_err(|e| e.to_string())?
    {
        Value::Nil => Vec::new(),
        value => string_list(value, path, 1024)?
            .iter()
            .map(|network| network.parse().map_err(|error| format!("{path}: {error}")))
            .collect::<Result<_, String>>()?,
    };
    if trusted_proxies.is_empty() {
        return Err(format!(
            "{path}: list the load balancer addresses or CIDR blocks allowed to send PROXY headers"
        ));
    }
    Ok(Some(ProxyProtocol {
        listeners,
        trusted_proxies,
    }))
}

/// `rate_limit = false` turns the connection limit off; `None` means unset,
/// so the caller applies the default for the configured hooks.
fn connection_rate_limit(root: &Table) -> Result<Option<Option<RateLimit>>, String> {
    match root.get::<Value>("rate_limit").map_err(|e| e.to_string())? {
        Value::Nil => Ok(None),
        Value::Boolean(false) => Ok(Some(None)),
        Value::Table(_) => rate_limit(root, "rate_limit").map(Some),
        value => Err(format!(
            "rate_limit: expected a table or false, got {}",
            value.type_name()
        )),
    }
}

fn rate_limit(root: &Table, path: &str) -> Result<Option<RateLimit>, String> {
    options(
        root,
        path,
        &[
            "per_ip_per_second",
            "per_ip_burst",
            "global_per_second",
            "global_burst",
            "max_ips",
        ],
    )?
    .map(|t| {
        let default = RateLimit::default();
        Ok(RateLimit {
            per_ip_per_second: integer(
                &t,
                path,
                "per_ip_per_second",
                default.per_ip_per_second,
                1_000_000,
            )?,
            per_ip_burst: integer(&t, path, "per_ip_burst", default.per_ip_burst, 1_000_000)?,
            global_per_second: integer(
                &t,
                path,
                "global_per_second",
                default.global_per_second,
                1_000_000,
            )?,
            global_burst: integer(&t, path, "global_burst", default.global_burst, 1_000_000)?,
            max_ips: integer(&t, path, "max_ips", default.max_ips, 1_000_000)?,
        })
    })
    .transpose()
}

fn address(value: &str, path: &str) -> io::Result<SocketAddr> {
    value
        .parse()
        .map_err(|error| invalid(format!("{path}: invalid socket address {value:?}: {error}")))
}

fn table(value: Value, path: &str) -> Result<Table, String> {
    match value {
        Value::Table(table) => Ok(table),
        _ => Err(format!(
            "{path}: expected a table, got {}",
            value.type_name()
        )),
    }
}

/// The `messages.toml` catalogue of every plugin the configuration enabled
/// with `rift.plugin`, persistent or script mode, by namespace (its folder
/// name). A plugin without the file has an empty one; a file that does not
/// parse fails the load.
fn plugin_messages(
    lua: &mlua::Lua,
    source: &crate::script::ScriptSource,
) -> Result<Vec<(String, crate::text::messages::Messages)>, String> {
    let persistent = lua
        .app_data_ref::<crate::script::PersistentPlugins>()
        .map(|records| {
            records
                .0
                .iter()
                .map(|(name, _)| name.clone())
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    let scripts = lua
        .app_data_ref::<crate::script::ScriptPlugins>()
        .map(|records| records.0.clone())
        .unwrap_or_default();
    persistent
        .into_iter()
        .chain(scripts)
        .map(|name| {
            let messages = match source.plugin_messages.get(&name) {
                None => Default::default(),
                Some(Ok(messages)) => messages.clone(),
                Some(Err(error)) => return Err(format!("plugin {name}: {error}")),
            };
            Ok((name, messages))
        })
        .collect()
}

fn string(value: Value, path: &str) -> Result<String, String> {
    match value {
        Value::String(value) => value
            .to_str()
            .map(|s| s.to_owned())
            .map_err(|e| format!("{path}: {e}")),
        _ => Err(format!(
            "{path}: expected a string, got {}",
            value.type_name()
        )),
    }
}

fn fields(table: &Table, allowed: &[&str], path: &str) -> Result<(), String> {
    for pair in table.clone().pairs::<Value, Value>() {
        let (key, _) = pair.map_err(|e| e.to_string())?;
        let key = string(key, path)?;
        if !allowed.contains(&key.as_str()) {
            return Err(format!(
                "{path}.{key}: unknown field (expected {})",
                allowed.join(", ")
            ));
        }
    }
    Ok(())
}

/// The client versions a backend, a service group or the proxy translates
/// for: `true` or `"all"`, `false` or `"none"`, `"newer"`, `"older"`, one
/// version pattern, or a list of patterns.
pub(crate) fn client_versions(value: Value, path: &str) -> Result<ClientVersions, String> {
    let patterns = match value {
        Value::Boolean(true) => return Ok(ClientVersions::all()),
        Value::Boolean(false) => return Ok(ClientVersions::none()),
        Value::String(pattern) => vec![pattern.to_string_lossy()],
        Value::Table(list) => {
            let mut patterns = Vec::new();
            for pair in list.pairs::<Value, Value>() {
                let (key, pattern) = pair.map_err(|e| e.to_string())?;
                if !matches!(key, Value::Integer(_)) {
                    return Err(format!(
                        "{path}: expected a list of version patterns such as {{ \"1.20.*\", \"1.21.4\" }}"
                    ));
                }
                patterns.push(string(pattern, path)?);
            }
            patterns
        }
        value => {
            return Err(format!(
                "{path}: expected true, false, \"all\", \"none\", \"newer\", \"older\" or version patterns, got {}",
                value.type_name()
            ));
        }
    };
    ClientVersions::parse(patterns.iter().map(String::as_str))
        .map_err(|error| format!("{path}: {error}"))
}

/// Backends are `"host:port"`, or `{ address = "host:port", version = "1.21.6" }`
/// for a server on another Minecraft version than its players; `translation`
/// there names the client versions translated for it.
fn backends(value: Value) -> Result<BTreeMap<String, Backend>, String> {
    let mut result = BTreeMap::new();
    for pair in table(value, "backends")?.pairs::<Value, Value>() {
        let (key, value) = pair.map_err(|e| e.to_string())?;
        let name = string(key, "backends key")?;
        if name.trim().is_empty() {
            return Err("backends: names must not be empty".into());
        }
        let path = format!("backends.{name}");
        let backend = match value {
            Value::Table(entry) => {
                fields(&entry, &["address", "version", "translation"], &path)?;
                let address = string(
                    entry.get("address").map_err(|e| e.to_string())?,
                    &format!("{path}.address"),
                )?;
                let backend =
                    Backend::parse(&address).map_err(|error| format!("{path}: {error}"))?;
                let backend = match entry.get::<Value>("version").map_err(|e| e.to_string())? {
                    Value::Nil => backend,
                    version => {
                        let version = string(version, &format!("{path}.version"))?;
                        let protocol = crate::protocol::ProtocolVersion::from_release(&version)
                            .ok_or_else(|| {
                                format!("{path}.version: unsupported Minecraft version {version:?}")
                            })?;
                        backend.with_version(protocol)
                    }
                };
                match entry
                    .get::<Value>("translation")
                    .map_err(|e| e.to_string())?
                {
                    Value::Nil => backend,
                    clients => backend
                        .with_clients(client_versions(clients, &format!("{path}.translation"))?),
                }
            }
            value => Backend::parse(&string(value, &path)?)
                .map_err(|error| format!("{path}: {error}"))?,
        };
        result.insert(name, backend);
    }
    Ok(result)
}

fn strings(value: Value, path: &str) -> Result<BTreeMap<String, String>, String> {
    let table = table(value, path)?;
    let mut result = BTreeMap::new();
    for pair in table.pairs::<Value, Value>() {
        let (key, value) = pair.map_err(|e| e.to_string())?;
        let key = string(key, &format!("{path} key"))?;
        if key.trim().is_empty() {
            return Err(format!("{path}: names must not be empty"));
        }
        result.insert(key.clone(), string(value, &format!("{path}.{key}"))?);
    }
    if result.is_empty() && path != "backends" {
        return Err(format!("{path}: must not be empty"));
    }
    Ok(result)
}

fn addresses(value: Value, path: &str) -> Result<BTreeMap<String, SocketAddr>, String> {
    strings(value, path)?
        .into_iter()
        .map(|(name, value)| {
            address(&value, &format!("{path}.{name}"))
                .map(|address| (name, address))
                .map_err(|e| e.to_string())
        })
        .collect()
}

fn positive_integer(table: &Table, key: &str, default: usize, max: usize) -> Result<usize, String> {
    integer(table, "limits", key, default, max)
}

fn options_map(root: &Table, key: &str) -> Result<Option<Table>, String> {
    match root.get::<Value>(key).map_err(|e| e.to_string())? {
        Value::Nil => Ok(None),
        value => table(value, key).map(Some),
    }
}

fn options(root: &Table, key: &str, allowed: &[&str]) -> Result<Option<Table>, String> {
    let result = options_map(root, key)?;
    if let Some(t) = &result {
        fields(t, allowed, key)?;
    }
    Ok(result)
}

fn integer(
    table: &Table,
    path: &str,
    key: &str,
    default: usize,
    max: usize,
) -> Result<usize, String> {
    let value: Value = table.get(key).map_err(|e| e.to_string())?;
    // LuaJIT can represent integral arithmetic results as floating-point numbers.
    let number = match value {
        Value::Nil => return Ok(default),
        Value::Integer(value) if value > 0 && value as u64 <= max as u64 => {
            return Ok(value as usize);
        }
        Value::Number(value) => value,
        _ => return Err(format!("{path}.{key}: expected an integer in 1..={max}")),
    };
    if !number.is_finite() || number.fract() != 0.0 || number < 1.0 || number >= (max as f64 + 1.0)
    {
        return Err(format!("{path}.{key}: expected an integer in 1..={max}"));
    }
    Ok(number as usize)
}

#[cfg(test)]
mod tests;
