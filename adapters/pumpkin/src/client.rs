//! Bridge Pumpkin UUIDs and the native plugin lifecycle to the shared SDK.
use crate::{CommandReply, Config, ContextSet, Metadata, Offline, Subject, unix_now};
use rift_permissions::{
    Uuid as Id,
    context::{GROUP, RESERVED, SERVER},
};
use rift_permissions_client::{
    Client as Permissions, Config as Connection, OfflinePolicy, RiftPermissions,
};
use std::{io, sync::Arc};
use uuid::Uuid;

#[derive(Clone)]
pub struct Client {
    config: Arc<Config>,
    permissions: Permissions,
}

fn convert(id: Uuid) -> Id {
    Id::from_bytes(*id.as_bytes())
}

impl Client {
    pub fn start(config: Config) -> io::Result<Self> {
        let connection = Connection {
            address: config.address.clone(),
            addresses: config.addresses.clone(),
            server_name: config.server_name.clone(),
            ca: config.ca.clone(),
            token_env: config.token_env.clone(),
            server: config.server.clone(),
            group: config.group.clone(),
            join_timeout: config.join_timeout,
            request_timeout: config.request_timeout,
            offline_policy: match config.offline_policy {
                Offline::Deny => OfflinePolicy::Deny,
                Offline::LastSnapshot => OfflinePolicy::LastSnapshot(config.snapshot_file.clone()),
                Offline::FallbackFile => OfflinePolicy::FallbackFile(config.fallback_file.clone()),
            },
        };
        let token = std::env::var(&config.token_env).map_err(|_| {
            io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("Missing {}", config.token_env),
            )
        })?;
        let permissions =
            Permissions::start_with_token(connection, token).map_err(io::Error::other)?;
        Ok(Self {
            config: Arc::new(config),
            permissions,
        })
    }

    pub fn config(&self) -> &Config {
        &self.config
    }
    pub fn permissions(&self) -> &Permissions {
        &self.permissions
    }
    pub fn is_available(&self) -> bool {
        self.permissions.is_online()
    }
    pub fn revision(&self) -> Option<u64> {
        let revision = self.permissions.revision();
        (self.is_available() || revision != 0).then_some(revision)
    }

    /// Orphaned pre-login snapshots expire in one minute.
    pub async fn pre_login(&self, id: Uuid) -> bool {
        self.permissions.pre_login(convert(id)).await
    }
    pub fn joined(&self, id: Uuid) {
        self.permissions.joined(convert(id))
    }
    pub fn leave(&self, id: Uuid) {
        self.permissions.leave(convert(id))
    }
    pub fn subject(&self, id: Uuid) -> Option<Arc<Subject>> {
        self.permissions.subject(convert(id))
    }

    pub fn scoped(&self, mut contexts: ContextSet) -> ContextSet {
        contexts
            .set(SERVER, &self.config.server)
            .expect("validated server");
        contexts.remove_key(GROUP);
        if let Some(group) = &self.config.group {
            contexts.insert(GROUP, group).expect("validated group");
        }
        contexts
    }

    pub fn check(&self, id: Uuid, node: &str, contexts: &ContextSet) -> Option<bool> {
        match self.subject(id) {
            Some(data) => data
                .check(node, &self.scoped(contexts.clone()), unix_now())
                .as_option(),
            None => Some(false),
        }
    }

    pub fn metadata(&self, id: Uuid, contexts: &ContextSet) -> Option<Metadata> {
        Some(
            self.subject(id)?
                .meta(&self.scoped(contexts.clone()), unix_now()),
        )
    }

    /// Only configured calculator keys are sent to the proxy.
    pub async fn report_contexts(&self, id: Uuid, active: &ContextSet) -> io::Result<bool> {
        let keys = &self.config.report_contexts;
        if keys.is_empty() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "report_contexts is disabled",
            ));
        }
        let custom = ContextSet::from_pairs(
            active
                .iter()
                .filter(|(key, _)| keys.contains(*key) && !RESERVED.contains(key)),
        )
        .map_err(io::Error::other)?;
        self.permissions
            .report_context(convert(id), custom)
            .await
            .map_err(io::Error::other)
    }

    pub async fn command(&self, actor: Option<Uuid>, line: &str) -> io::Result<CommandReply> {
        self.permissions
            .command(actor.map(convert), line)
            .await
            .map_err(io::Error::other)
    }

    pub async fn command_args(
        &self,
        actor: Option<Uuid>,
        args: Vec<String>,
    ) -> io::Result<rift_permissions::wire::CommandArgsReply> {
        self.permissions
            .command_args(actor.map(convert), args)
            .await
            .map_err(io::Error::other)
    }

    pub fn close(&self) {
        if let Err(error) = self.permissions.shutdown() {
            log::warn!("Cannot save Rift permission snapshots: {error}");
        }
    }
}
