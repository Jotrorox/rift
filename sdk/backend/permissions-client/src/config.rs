use std::{
    collections::{BTreeMap, BTreeSet},
    path::PathBuf,
    time::Duration,
};

use rift_permissions::{
    CompiledSubject, Group, User, Uuid, compile, subject::normalize_group, unix_now,
};
use serde::{Deserialize, Deserializer};

use crate::Error;

/// How to reach the proxy and what to do without it. Deserialises from the
/// JSON (or any serde format) a plugin keeps in its configuration file:
///
/// ```json
/// {"address": "proxy.internal:7443", "server_name": "proxy.internal", "ca": "certs/ca.pem",
///  "token_env": "RIFT_SURVIVAL_1_TOKEN", "server": "survival-1",
///  "join_timeout_ms": 2000, "request_timeout_ms": 5000,
///  "offline_policy": {"mode": "last_snapshot", "path": "replica.json"}}
/// ```
///
/// On a server Rift manages with a `messaging` block, every connection field
/// may be left out: [`Config::with_environment`] (which
/// [`Client::start`](crate::Client::start) applies) fills what is unset from
/// the `RIFT_*` variables Rift sets for the process, so one configuration
/// file serves every instance of a group.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    /// `host:port` of the proxy's messaging listener (`RIFT_BUS_ADDRESS`).
    #[serde(default)]
    pub address: String,
    /// Every address of the proxy's bus, such as the peers of a Rift
    /// cluster (`RIFT_BUS_ADDRESSES`). The client tries `address` first and
    /// then these in turn, and moves on to the next one when a connection
    /// is lost.
    #[serde(default)]
    pub addresses: Vec<String>,
    /// The name the proxy's certificate is verified against
    /// (`RIFT_BUS_SERVER_NAME`).
    #[serde(default)]
    pub server_name: String,
    /// PEM file with the CA or the proxy's own certificate (`RIFT_BUS_CERT`).
    #[serde(default)]
    pub ca: PathBuf,
    /// Environment variable that holds the bus token of this backend's
    /// principal (conventionally `server.<name>`); `RIFT_BUS_TOKEN` if unset.
    #[serde(default)]
    pub token_env: String,
    /// This backend's name: sent in `hello` and filled in as the `server`
    /// context when a check does not name one (`RIFT_SERVER_NAME`).
    #[serde(default)]
    pub server: String,
    /// This backend's service group, when it is an instance of one (`lobby`
    /// for `lobby-2`): filled in as the `group` context together with
    /// `server`. `None` outside a group.
    #[serde(default)]
    pub group: Option<String>,
    /// How long [`Client::join`](crate::Client::join) waits for a snapshot.
    #[serde(
        rename = "join_timeout_ms",
        default = "default_join_timeout",
        deserialize_with = "millis"
    )]
    pub join_timeout: Duration,
    /// How long other requests (`apply`, commands, groups) wait for a reply.
    #[serde(
        rename = "request_timeout_ms",
        default = "default_request_timeout",
        deserialize_with = "millis"
    )]
    pub request_timeout: Duration,
    #[serde(default)]
    pub offline_policy: OfflinePolicy,
}

impl Config {
    /// A configuration with the default timeouts (2 s to join, 5 s for
    /// requests) and the [`OfflinePolicy::Deny`] policy.
    pub fn new(
        address: impl Into<String>,
        server_name: impl Into<String>,
        ca: impl Into<PathBuf>,
        token_env: impl Into<String>,
        server: impl Into<String>,
    ) -> Self {
        Self {
            address: address.into(),
            addresses: Vec::new(),
            server_name: server_name.into(),
            ca: ca.into(),
            token_env: token_env.into(),
            server: server.into(),
            group: None,
            join_timeout: default_join_timeout(),
            request_timeout: default_request_timeout(),
            offline_policy: OfflinePolicy::Deny,
        }
    }

    /// The same configuration for an instance of service group `group`.
    pub fn with_group(mut self, group: impl Into<String>) -> Self {
        self.group = Some(group.into());
        self
    }

    /// Everything from the `RIFT_*` variables Rift sets for a managed server
    /// with a bus login, with the default timeouts and offline policy.
    pub fn from_environment() -> Result<Self, Error> {
        let config = Self::new("", "", "", "", "").with_environment();
        config.check_complete()?;
        Ok(config)
    }

    /// Fill unset connection fields from the environment: `address` from
    /// `RIFT_BUS_ADDRESS`, `addresses` from `RIFT_BUS_ADDRESSES` (whose first
    /// entry also stands in for a missing `RIFT_BUS_ADDRESS`), `server_name` from `RIFT_BUS_SERVER_NAME` (else the
    /// host of `address`), `ca` from `RIFT_BUS_CERT`, `server` from
    /// `RIFT_SERVER_NAME`, `group` from `RIFT_SERVER_GROUP`, and the token
    /// variable `RIFT_BUS_TOKEN`. Set fields win.
    pub fn with_environment(self) -> Self {
        self.with_variables(|name| std::env::var(name).ok().filter(|value| !value.is_empty()))
    }

    /// [`Config::with_environment`] over any variable lookup, for tests.
    pub fn with_variables(mut self, variable: impl Fn(&str) -> Option<String>) -> Self {
        let fill = |field: &mut String, name: &str| {
            if field.is_empty()
                && let Some(value) = variable(name)
            {
                *field = value;
            }
        };
        let managed = self.address.is_empty() && self.addresses.is_empty();
        if managed && let Some(list) = variable("RIFT_BUS_ADDRESSES") {
            self.addresses = list
                .split(',')
                .map(str::trim)
                .filter(|address| !address.is_empty())
                .map(str::to_owned)
                .collect();
        }
        if self.address.is_empty()
            && let Some(first) = self.addresses.first()
        {
            self.address = first.clone();
        }
        if managed {
            fill(&mut self.address, "RIFT_BUS_ADDRESS");
        }
        fill(&mut self.server_name, "RIFT_BUS_SERVER_NAME");
        if self.server_name.is_empty()
            && let Some((host, _)) = self.address.rsplit_once(':')
        {
            self.server_name = host.trim_matches(['[', ']']).to_owned();
        }
        fill(&mut self.server, "RIFT_SERVER_NAME");
        if self.ca.as_os_str().is_empty()
            && let Some(path) = variable("RIFT_BUS_CERT")
        {
            self.ca = path.into();
        }
        if self.group.is_none() {
            self.group = variable("RIFT_SERVER_GROUP");
        }
        if self.token_env.is_empty() {
            self.token_env = "RIFT_BUS_TOKEN".into();
        }
        self
    }

    /// Fail naming the first connection field neither the configuration
    /// nor the environment set.
    pub(crate) fn check_complete(&self) -> Result<(), Error> {
        for (field, value, variable) in [
            ("address", self.address.is_empty(), "RIFT_BUS_ADDRESS"),
            ("server", self.server.is_empty(), "RIFT_SERVER_NAME"),
            ("ca", self.ca.as_os_str().is_empty(), "RIFT_BUS_CERT"),
        ] {
            if value {
                return Err(Error::Config(format!(
                    "{field} is not set, and neither is {variable} (Rift sets it for managed servers with a messaging block)"
                )));
            }
        }
        Ok(())
    }
}

fn default_join_timeout() -> Duration {
    Duration::from_secs(2)
}

fn default_request_timeout() -> Duration {
    Duration::from_secs(5)
}

fn millis<'de, D: Deserializer<'de>>(deserializer: D) -> Result<Duration, D::Error> {
    u64::deserialize(deserializer).map(Duration::from_millis)
}

/// What a player without a snapshot from the proxy gets, when the proxy is
/// unreachable or does not answer within the join timeout.
///
/// JSON: `{"mode": "deny"}`, `{"mode": "last_snapshot", "path": "replica.json"}`
/// or `{"mode": "fallback_file", "path": "fallback.json"}`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize)]
#[serde(tag = "mode", content = "path", rename_all = "snake_case")]
pub enum OfflinePolicy {
    /// Every check is `Undefined`, so plugin defaults and op levels apply.
    #[default]
    Deny,
    /// Persist the replica to this file on [`Client::shutdown`] and load it
    /// on start, so players known before a restart keep their permissions.
    ///
    /// [`Client::shutdown`]: crate::Client::shutdown
    LastSnapshot(PathBuf),
    /// Compile players from a static file the operator wrote for
    /// emergencies: groups and users in the typed node format of
    /// `docs/permissions-backends.md`, compiled locally exactly as the proxy
    /// would. A player the file does not list gets the `default` group. The
    /// file is read and validated on start.
    ///
    /// ```json
    /// {"groups": [{"name": "default", "nodes": [{"kind": "permission", "key": "essentials.spawn", "value": true}]},
    ///             {"name": "staff", "weight": 100, "nodes": [{"kind": "permission", "key": "essentials.*", "value": true},
    ///                                                       {"kind": "prefix", "priority": 100, "text": "&c[Staff] "}]}],
    ///  "users": [{"uuid": "0123456789abcdef0123456789abcdef", "nodes": [{"kind": "inherit", "group": "staff", "value": true}]}]}
    /// ```
    FallbackFile(PathBuf),
}

/// A parsed [`OfflinePolicy::FallbackFile`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct Fallback {
    expiries: BTreeSet<u64>,
    groups: BTreeMap<String, Group>,
    users: BTreeMap<Uuid, User>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct FallbackFile {
    #[serde(default)]
    groups: Vec<Group>,
    #[serde(default)]
    users: Vec<User>,
}

impl Fallback {
    /// Parse and validate a fallback file's JSON: names are normalised and
    /// every listed user must compile.
    pub(crate) fn parse(json: &str) -> Result<Self, Error> {
        let bad = |error: &dyn std::fmt::Display| Error::Config(format!("fallback file: {error}"));
        let file: FallbackFile = serde_json::from_str(json).map_err(|e| bad(&e))?;
        let mut groups = BTreeMap::new();
        for mut group in file.groups {
            group.name = normalize_group(&group.name).map_err(|e| bad(&e))?;
            if groups.insert(group.name.clone(), group).is_some() {
                return Err(bad(&"a group is listed twice"));
            }
        }
        let mut users = BTreeMap::new();
        for mut user in file.users {
            if let Some(primary) = &mut user.primary_group {
                *primary = normalize_group(primary).map_err(|e| bad(&e))?;
            }
            if users.insert(user.uuid, user).is_some() {
                return Err(bad(&"a user is listed twice"));
            }
        }
        let expiries = groups
            .values()
            .flat_map(|group| &group.nodes)
            .chain(users.values().flat_map(|user| &user.nodes))
            .filter_map(|node| node.expires_at)
            .collect();
        compile(&User::new(Uuid::default()), &groups, unix_now(), 0).map_err(|e| bad(&e))?;
        let fallback = Self {
            groups,
            users,
            expiries,
        };
        for uuid in fallback.users.keys() {
            fallback.subject(*uuid).map_err(|e| bad(&e))?;
        }
        Ok(fallback)
    }

    pub(crate) fn next_expiry(&self, now: u64) -> Option<u64> {
        self.expiries.range(now.saturating_add(1)..).next().copied()
    }

    /// The player's compiled subject at revision 0, so any snapshot from the
    /// proxy replaces it.
    pub(crate) fn subject(&self, uuid: Uuid) -> Result<CompiledSubject, rift_permissions::Error> {
        let user = self
            .users
            .get(&uuid)
            .cloned()
            .unwrap_or_else(|| User::new(uuid));
        compile(&user, &self.groups, unix_now(), 0)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rift_permissions::{ContextSet, Tristate};

    #[test]
    fn config_json_defaults() {
        let config: Config = serde_json::from_str(
            r#"{"address": "127.0.0.1:7443", "server_name": "localhost", "ca": "ca.pem",
                "token_env": "TOKEN", "server": "lobby"}"#,
        )
        .unwrap();
        assert_eq!(
            config,
            Config::new("127.0.0.1:7443", "localhost", "ca.pem", "TOKEN", "lobby")
        );
        let instance: Config = serde_json::from_str(
            r#"{"address": "127.0.0.1:7443", "server_name": "localhost", "ca": "ca.pem",
                "token_env": "TOKEN", "server": "lobby-2", "group": "lobby"}"#,
        )
        .unwrap();
        assert_eq!(instance.group.as_deref(), Some("lobby"));
        // A template for every instance leaves the connection to Rift.
        let template: Config =
            serde_json::from_str(r#"{"offline_policy": {"mode": "deny"}}"#).unwrap();
        let variables = std::collections::HashMap::from([
            ("RIFT_BUS_ADDRESS", "10.0.0.2:7443"),
            ("RIFT_BUS_CERT", "/srv/lobby-3/rift-bus.pem"),
            ("RIFT_SERVER_NAME", "lobby-3"),
            ("RIFT_SERVER_GROUP", "lobby"),
        ]);
        let filled = template
            .clone()
            .with_variables(|name| variables.get(name).map(|value| (*value).to_owned()));
        assert_eq!(filled.address, "10.0.0.2:7443");
        assert_eq!(filled.server_name, "10.0.0.2");
        assert_eq!(filled.ca, PathBuf::from("/srv/lobby-3/rift-bus.pem"));
        assert_eq!(filled.server, "lobby-3");
        assert_eq!(filled.group.as_deref(), Some("lobby"));
        assert_eq!(filled.token_env, "RIFT_BUS_TOKEN");
        assert!(filled.check_complete().is_ok());
        assert!(filled.addresses.is_empty());
        // In a cluster every peer is listed.
        let cluster = template.clone().with_variables(|name| match name {
            "RIFT_BUS_ADDRESSES" => Some("10.0.0.2:7443, 10.0.0.3:7443,".to_owned()),
            "RIFT_BUS_ADDRESS" => Some("10.0.0.4:7443".to_owned()),
            _ => None,
        });
        assert_eq!(cluster.address, "10.0.0.2:7443");
        assert_eq!(cluster.addresses, ["10.0.0.2:7443", "10.0.0.3:7443"]);
        // Configured values win; without either, the error names both.
        let explicit = Config::new("a:1", "a", "ca.pem", "T", "fixed")
            .with_variables(|name| variables.get(name).map(|value| (*value).to_owned()));
        assert_eq!(
            (explicit.server.as_str(), explicit.token_env.as_str()),
            ("fixed", "T")
        );
        let error = template
            .with_variables(|_| None)
            .check_complete()
            .unwrap_err();
        assert!(error.to_string().contains("RIFT_BUS_ADDRESS"), "{error}");
        let policy: OfflinePolicy =
            serde_json::from_str(r#"{"mode": "fallback_file", "path": "f.json"}"#).unwrap();
        assert_eq!(policy, OfflinePolicy::FallbackFile("f.json".into()));
        assert_eq!(
            serde_json::from_str::<OfflinePolicy>(r#"{"mode": "deny"}"#).unwrap(),
            OfflinePolicy::Deny
        );
    }

    #[test]
    fn fallback_file_compiles_like_the_proxy() {
        let fallback = Fallback::parse(
            r#"{"groups": [
                  {"name": "default", "nodes": [{"kind": "permission", "key": "spawn", "value": true}]},
                  {"name": "Staff", "weight": 100, "nodes": [
                     {"kind": "permission", "key": "essentials.*", "value": true},
                     {"kind": "prefix", "priority": 100, "text": "[Staff] "}]}],
                "users": [{"uuid": "00000000000000000000000000000001",
                           "nodes": [{"kind": "inherit", "group": "staff", "value": true}]}]}"#,
        )
        .unwrap();
        let none = ContextSet::new();
        let staff = fallback.subject(Uuid::from_u128(1)).unwrap();
        assert_eq!(staff.revision, 0);
        assert_eq!(staff.check("essentials.fly", &none, 0), Tristate::True);
        assert_eq!(staff.check("spawn", &none, 0), Tristate::True);
        assert_eq!(staff.meta(&none, 0).prefix.as_deref(), Some("[Staff] "));
        let guest = fallback.subject(Uuid::from_u128(2)).unwrap();
        assert_eq!(guest.check("essentials.fly", &none, 0), Tristate::Undefined);
        assert!(Fallback::parse(r#"{"groups": [{"name": "a b"}]}"#).is_err());
        assert!(Fallback::parse(r#"{"users": [{"uuid": "x"}]}"#).is_err());
        assert!(
            Fallback::parse(
                r#"{"users": [{"uuid":"00000000000000000000000000000001"},
                           {"uuid":"00000000000000000000000000000001"}]}"#
            )
            .is_err()
        );
        assert!(Fallback::parse(r#"{"groups":[{"name":"vip"},{"name":"VIP"}]}"#).is_err());
        assert!(Fallback::parse(r#"{"extra": 1}"#).is_err());
    }
}
