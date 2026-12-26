//! Per-instance connection configuration. Tokens are never read from TOML.
use std::{
    collections::BTreeSet,
    env, fs, io,
    path::{Path, PathBuf},
    time::Duration,
};

use serde::Deserialize;

use crate::{
    ContextSet,
    subject::{RESERVED, valid_key},
};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Default, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Offline {
    #[default]
    Deny,
    LastSnapshot,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Settings {
    server: Option<String>,
    group: Option<String>,
    address: Option<String>,
    server_name: Option<String>,
    token_env: Option<String>,
    ca: Option<PathBuf>,
    offline_policy: Offline,
    report_contexts: Vec<String>,
    join_timeout_ms: Option<u64>,
    request_timeout_ms: Option<u64>,
}

pub struct Config {
    pub server: String,
    pub group: Option<String>,
    pub address: String,
    pub server_name: String,
    pub token_env: String,
    pub ca: PathBuf,
    pub offline_policy: Offline,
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
offline_policy = "deny"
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
                if env::var_os("RIFT_BUS_ADDRESS").is_none() {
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
        let address = required(input.address, "RIFT_BUS_ADDRESS")?;
        let (host, port) = address
            .rsplit_once(':')
            .ok_or_else(|| invalid("Expected host:port"))?;
        if host.is_empty() || port.parse::<u16>().unwrap_or(0) == 0 {
            return Err(invalid("Expected host:port"));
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
        contexts.insert("server", &server).map_err(invalid)?;
        if let Some(name) = &group {
            contexts.insert("group", name).map_err(invalid)?;
        }
        let mut report_contexts = BTreeSet::new();
        for key in input.report_contexts {
            let key = key.to_ascii_lowercase();
            if !valid_key(&key)
                || RESERVED.contains(&key.as_str())
                || report_contexts.len() == 32
                || !report_contexts.insert(key)
            {
                return Err(invalid(
                    "report_contexts must list up to 32 distinct custom keys",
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
            server_name,
            ca: folder.join(ca),
            token_env,
            offline_policy: input.offline_policy,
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
        assert!(c.report_contexts.is_empty());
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
            "report_contexts=['World']",
            "report_contexts=['region','REGION']",
            "report_contexts=['bad key']",
        ] {
            assert!(Config::parse(folder, bad, get).is_err());
        }
    }
}
