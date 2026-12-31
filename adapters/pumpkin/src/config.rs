//! Per-instance connection configuration. Tokens are never read from TOML.
use std::{
    collections::BTreeSet,
    env, fs, io,
    path::{Path, PathBuf},
    time::Duration,
};

use serde::Deserialize;

use crate::ContextSet;
use rift_permissions::context::RESERVED;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Default, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Offline {
    #[default]
    Deny,
    LastSnapshot,
    FallbackFile,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Settings {
    server: Option<String>,
    group: Option<String>,
    address: Option<String>,
    addresses: Vec<String>,
    server_name: Option<String>,
    token_env: Option<String>,
    ca: Option<PathBuf>,
    offline_policy: Offline,
    snapshot_file: Option<PathBuf>,
    fallback_file: Option<PathBuf>,
    register_permissions: bool,
    report_contexts: Vec<String>,
    join_timeout_ms: Option<u64>,
    request_timeout_ms: Option<u64>,
}

pub struct Config {
    pub server: String,
    pub group: Option<String>,
    pub address: String,
    pub addresses: Vec<String>,
    pub server_name: String,
    pub token_env: String,
    pub ca: PathBuf,
    pub offline_policy: Offline,
    pub snapshot_file: PathBuf,
    pub fallback_file: PathBuf,
    pub register_permissions: bool,
    pub report_contexts: BTreeSet<String>,
    pub join_timeout: Duration,
    pub request_timeout: Duration,
}

fn invalid(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, message.into())
}

const EXAMPLE: &str = r#"# Fill these in or supply the corresponding RIFT_* environment variables.
# address = "127.0.0.1:7443"
# server_name = "localhost"
# ca = "ca.pem"
# server = "lobby"
# group = "lobbies"
token_env = "RIFT_BUS_TOKEN"
join_timeout_ms = 2000
request_timeout_ms = 5000
# "deny", "last_snapshot" or "fallback_file".
offline_policy = "deny"
snapshot_file = "replica.json"
fallback_file = "fallback.json"
# Announce discovered plugin declarations with rift.perms.register.
register_permissions = false
# Optional calculator keys, e.g. ["region", "tag"]. Match permissions.report_contexts
# on the proxy and grant rift.perms.context to this server.NAME principal.
report_contexts = []
"#;

impl Config {
    pub fn load(folder: &Path) -> io::Result<Self> {
        let file = folder.join("config.toml");
        let text = match fs::read_to_string(&file) {
            Ok(text) => text,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                if env::var_os("RIFT_BUS_ADDRESS").is_none()
                    && env::var_os("RIFT_BUS_ADDRESSES").is_none()
                {
                    fs::create_dir_all(folder)?;
                    use io::Write;
                    fs::File::create_new(file)?.write_all(EXAMPLE.as_bytes())?;
                }
                String::new()
            }
            Err(error) => return Err(error),
        };
        Self::parse(folder, &text, |name| env::var(name).ok())
    }

    fn parse(folder: &Path, text: &str, get: impl Fn(&str) -> Option<String>) -> io::Result<Self> {
        let input: Settings = toml::from_str(text).map_err(|error| {
            // A literal "token = ..." typo must not expose the supplied secret in diagnostics.
            invalid(format!(
                "Invalid config.toml: {}",
                error.message().lines().next().unwrap_or("syntax error")
            ))
        })?;
        let required = |value: Option<String>, env: &str| {
            value
                .or_else(|| get(env))
                .filter(|v| !v.is_empty())
                .ok_or_else(|| invalid(format!("Missing {env} or equivalent config.toml setting")))
        };
        let mut addresses = input.addresses;
        if input.address.is_none()
            && addresses.is_empty()
            && let Some(list) = get("RIFT_BUS_ADDRESSES")
        {
            addresses.extend(
                list.split(',')
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(str::to_owned),
            );
        }
        let address = required(
            input.address.or_else(|| addresses.first().cloned()),
            "RIFT_BUS_ADDRESS",
        )?;
        let mut seen = BTreeSet::from([address.clone()]);
        addresses.retain(|a| seen.insert(a.clone()));
        fn address_host(address: &str) -> io::Result<&str> {
            let (host, port) = address
                .rsplit_once(':')
                .ok_or_else(|| invalid("Expected host:port"))?;
            if host.is_empty()
                || host.contains(char::is_whitespace)
                || port.parse::<u16>().unwrap_or(0) == 0
            {
                return Err(invalid("Expected host:port"));
            }
            Ok(host)
        }
        let host = address_host(&address)?;
        for peer in &addresses {
            address_host(peer)?;
        }
        let server_name = input
            .server_name
            .or_else(|| get("RIFT_BUS_SERVER_NAME"))
            .unwrap_or_else(|| host.trim_matches(['[', ']']).to_owned());
        let ca = input
            .ca
            .or_else(|| get("RIFT_BUS_CERT").map(PathBuf::from))
            .filter(|p| !p.as_os_str().is_empty())
            .ok_or_else(|| invalid("Set ca or RIFT_BUS_CERT"))?;
        let server = required(input.server, "RIFT_SERVER_NAME")?;
        let group = input
            .group
            .or_else(|| get("RIFT_SERVER_GROUP"))
            .filter(|v| !v.is_empty());
        let mut contexts = ContextSet::new();
        contexts
            .insert("server", &server)
            .map_err(|e| invalid(e.to_string()))?;
        if let Some(name) = &group {
            contexts
                .insert("group", name)
                .map_err(|e| invalid(e.to_string()))?;
        }
        let mut report_contexts = BTreeSet::new();
        for key in input.report_contexts {
            let key = key.to_ascii_lowercase();
            if ContextSet::of(&key, "value").is_err()
                || RESERVED.contains(&key.as_str())
                || report_contexts.len() == 64
                || !report_contexts.insert(key)
            {
                return Err(invalid(
                    "report_contexts must list up to 64 distinct custom keys",
                ));
            }
        }
        let token_env = input
            .token_env
            .unwrap_or_else(|| "RIFT_BUS_TOKEN".to_owned());
        if token_env.is_empty()
            || !token_env
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_')
        {
            return Err(invalid("Invalid token_env variable name"));
        }
        let timeout = |ms| {
            if (1..=120000).contains(&ms) {
                Ok(Duration::from_millis(ms))
            } else {
                Err(invalid("Timeout must be between 1 ms and 120 s"))
            }
        };
        Ok(Self {
            server,
            group,
            address,
            addresses,
            server_name,
            ca: folder.join(ca),
            token_env,
            offline_policy: input.offline_policy,
            snapshot_file: folder
                .join(input.snapshot_file.unwrap_or_else(|| "replica.json".into())),
            fallback_file: folder.join(
                input
                    .fallback_file
                    .unwrap_or_else(|| "fallback.json".into()),
            ),
            register_permissions: input.register_permissions,
            report_contexts,
            join_timeout: timeout(input.join_timeout_ms.unwrap_or(2000))?,
            request_timeout: timeout(input.request_timeout_ms.unwrap_or(5000))?,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn explicit_settings_override_environment() {
        let get = |key: &str| match key {
            "RIFT_BUS_ADDRESS" => Some("localhost:7443".to_owned()),
            "RIFT_SERVER_NAME" => Some("game".to_owned()),
            "RIFT_BUS_CERT" => Some("ca.pem".to_owned()),
            _ => None,
        };
        let folder = Path::new("instance");
        let c = Config::parse(folder, EXAMPLE, get).unwrap();
        assert_eq!(c.address, "localhost:7443");
        assert_eq!(c.ca, folder.join("ca.pem"));
        assert_eq!(c.offline_policy, Offline::Deny);
        assert!(!c.register_permissions);
        assert!(c.report_contexts.is_empty());
        let custom = Config::parse(
            folder,
            "addresses=['one:7443','two:7443','one:7443','two:7443']\nregister_permissions=true\n\
             offline_policy='last_snapshot'\nsnapshot_file='cache/subjects.json'",
            get,
        )
        .unwrap();
        assert_eq!(custom.address, "one:7443");
        assert_eq!(custom.addresses, ["two:7443"]);
        assert_eq!(custom.snapshot_file, folder.join("cache/subjects.json"));
        assert_eq!(custom.offline_policy, Offline::LastSnapshot);
        assert!(custom.register_permissions);
        let fallback = Config::parse(folder, "offline_policy='fallback_file'", get).unwrap();
        assert_eq!(fallback.offline_policy, Offline::FallbackFile);
        assert_eq!(fallback.fallback_file, folder.join("fallback.json"));
        let custom = Config::parse(folder, "report_contexts=['Region','tag']", get).unwrap();
        assert!(custom.report_contexts.contains("region"));
        assert_eq!(
            Config::parse(folder, "server='lobby'", get).unwrap().server,
            "lobby"
        );
        for bad in [
            "token='literal-secret'",
            "request_timeout_ms=0",
            "server='a=b'",
            "address='localhost:0'",
            "addresses=['localhost:7443','bad:0']",
            "offline_policy='ignore'",
            "report_contexts=['World']",
            "report_contexts=['region','REGION']",
            "report_contexts=['bad key']",
        ] {
            assert!(Config::parse(folder, bad, get).is_err());
        }
    }
}
