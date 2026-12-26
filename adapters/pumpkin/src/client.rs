//! A single background task synchronizes active players. Permission checks
//! never block on a QUIC connection or hold a lock across an await.
use serde::Deserialize;
use serde_json::json;
use std::{
    collections::HashMap,
    io,
    sync::{Arc, PoisonError, RwLock, RwLockReadGuard, RwLockWriteGuard},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use tokio::{
    sync::{Notify, watch},
    task::JoinHandle,
    time::{sleep, timeout},
};
use uuid::Uuid;

use crate::{
    Config, ContextSet, Metadata, Offline, Subject,
    bus::{Connector, Session, invalid, request},
};

#[derive(Debug, Deserialize)]
pub struct CommandReply {
    pub accepted: bool,
    pub revision: u64,
    pub text: String,
}

#[derive(Clone, Copy, PartialEq, Eq, Deserialize)]
struct Version {
    revision: u64,
    expires: u64,
    started: u64,
}

struct Player {
    serial: u64,
    prelogin_deadline: Option<Instant>,
    snapshot: Option<(Version, Arc<Subject>)>,
    refused: Option<Version>,
}

#[derive(Default)]
struct State {
    closed: bool,
    players: HashMap<Uuid, Player>,
    serial: u64,
    version: Option<Version>,
    fresh_until: Option<Instant>,
    connection: Option<quinn::Connection>,
}

impl State {
    fn available(&self) -> bool {
        self.version.is_some()
            && self.fresh_until.is_some_and(|until| Instant::now() < until)
            && self
                .connection
                .as_ref()
                .is_some_and(|c| c.close_reason().is_none())
    }
}

struct Shared {
    config: Config,
    state: RwLock<State>,
    dirty: Notify,
    updated: watch::Sender<()>,
}

impl Shared {
    fn read(&self) -> RwLockReadGuard<'_, State> {
        self.state.read().unwrap_or_else(PoisonError::into_inner)
    }
    fn write(&self) -> RwLockWriteGuard<'_, State> {
        self.state.write().unwrap_or_else(PoisonError::into_inner)
    }

    fn expire_pending(&self) {
        let now = Instant::now();
        self.write()
            .players
            .retain(|_, player| player.prelogin_deadline.is_none_or(|end| end > now));
    }

    fn offline(&self) {
        let mut state = self.write();
        state.version = None;
        state.fresh_until = None;
        if let Some(connection) = state.connection.take() {
            connection.close(0u32.into(), b"offline");
        }
        if self.config.offline_policy == Offline::Deny {
            for p in state.players.values_mut() {
                p.snapshot = None;
            }
        }
        drop(state);
        self.updated.send_replace(());
    }

    async fn synchronize(&self, session: &Session) -> io::Result<()> {
        self.expire_pending();
        let wait = self.config.request_timeout;
        let connection = &session.connection;
        let version: Version = request(
            connection,
            "rift.perms.revision",
            json!({"watch":true}),
            wait,
        )
        .await?;
        let mut work: Vec<_> = {
            let mut state = self.write();
            if state.closed {
                return Ok(());
            }
            let reconnect = state.connection.is_none();
            state.connection = Some(connection.clone());
            state.version = Some(version);
            state.fresh_until = Some(Instant::now() + wait + Duration::from_secs(2));
            state
                .players
                .iter()
                .filter(|(_, p)| {
                    reconnect
                        || p.refused != Some(version)
                            && p.snapshot.as_ref().is_none_or(|(v, _)| *v != version)
                })
                .map(|(id, p)| (*id, p.serial))
                .collect()
        };
        let mut size = 16;
        while !work.is_empty() {
            let batch = &work[work.len().saturating_sub(size)..];
            let ids: Vec<_> = batch.iter().map(|(id, _)| id).collect();
            let subjects: Vec<Subject> = match request(
                connection,
                "rift.perms.subject.get",
                json!({"uuids":ids}),
                wait,
            )
            .await
            {
                Ok(items) => items,
                Err(e) if e.kind() == io::ErrorKind::InvalidInput && batch.len() > 1 => {
                    // A small max_payload_bytes may need a smaller response.
                    size = batch.len() / 2;
                    continue;
                }
                Err(e) if e.kind() == io::ErrorKind::InvalidInput => {
                    // One oversized player must not disconnect everyone else.
                    let (id, serial) = batch[0];
                    let mut state = self.write();
                    if let Some(p) = state.players.get_mut(&id)
                        && p.serial == serial
                    {
                        p.snapshot = None;
                        p.refused = Some(version);
                        log::warn!(
                            "Rift refused the permission snapshot for {id}. Check max_payload_bytes."
                        );
                    }
                    work.pop();
                    self.updated.send_replace(());
                    continue;
                }
                Err(e) => return Err(e),
            };
            if subjects.len() != batch.len()
                || subjects.iter().zip(batch).any(|(s, (id, _))| s.uuid != *id)
            {
                return Err(invalid("Unexpected permission batch"));
            }
            if subjects.iter().any(|s| s.revision != version.revision) {
                // A write committed after our revision request. Read a fresh revision.
                self.dirty.notify_one();
                return Ok(());
            }
            let mut state = self.write();
            for (subject, (id, serial)) in subjects.into_iter().zip(batch) {
                if let Some(p) = state.players.get_mut(id)
                    && p.serial == *serial
                {
                    p.refused = None;
                    p.snapshot = Some((version, Arc::new(subject)));
                }
            }
            self.updated.send_replace(());
            work.truncate(work.len() - batch.len());
        }
        Ok(())
    }

    async fn run(self: Arc<Self>, connector: Connector) {
        let mut delay = Duration::from_millis(250);
        let mut logged = false;
        loop {
            self.expire_pending();
            let result = match connector.open(&self.config).await {
                Ok(session) => loop {
                    if let Err(e) = self.synchronize(&session).await {
                        break e;
                    }
                    if logged {
                        log::info!("Rift permissions reconnected");
                    }
                    logged = false;
                    delay = Duration::from_millis(250);
                    tokio::select! {
                        _ = sleep(Duration::from_secs(1)) => (),
                        _ = self.dirty.notified() => (),
                        reason = session.connection.closed() => break io::Error::other(reason),
                    }
                },
                Err(e) => e,
            };
            self.offline();
            if !logged {
                log::warn!(
                    "Rift permissions unavailable ({result}), using {:?}",
                    self.config.offline_policy
                );
                logged = true;
            }
            sleep(delay).await;
            delay = (delay * 2).min(Duration::from_secs(10));
        }
    }
}

struct Worker(JoinHandle<()>);
impl Drop for Worker {
    fn drop(&mut self) {
        self.0.abort();
    }
}

/// Cloneable permission client. Call start on the runtime that should own its I/O.
#[derive(Clone)]
pub struct Client {
    shared: Arc<Shared>,
    worker: Arc<Worker>,
}

pub fn unix_now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

impl Client {
    pub fn start(config: Config) -> io::Result<Self> {
        let connector = Connector::new(&config)?;
        let shared = Arc::new(Shared {
            config,
            state: RwLock::default(),
            dirty: Notify::new(),
            updated: watch::channel(()).0,
        });
        let worker = tokio::runtime::Handle::try_current()
            .map_err(io::Error::other)?
            .spawn(shared.clone().run(connector));
        Ok(Self {
            shared,
            worker: Arc::new(Worker(worker)),
        })
    }

    pub fn config(&self) -> &Config {
        &self.shared.config
    }
    pub fn is_available(&self) -> bool {
        self.shared.read().available()
    }
    pub fn revision(&self) -> Option<u64> {
        self.shared.read().version.map(|v| v.revision)
    }

    fn track(&self, id: Uuid, online: bool) {
        let mut state = self.shared.write();
        if state.closed {
            return;
        }
        state.serial = state.serial.wrapping_add(1);
        let serial = state.serial;
        let deadline = (!online).then(|| Instant::now() + Duration::from_secs(60));
        let p = state.players.entry(id).or_insert(Player {
            serial,
            snapshot: None,
            refused: None,
            prelogin_deadline: deadline,
        });
        if online || p.prelogin_deadline.is_some() {
            p.prelogin_deadline = deadline;
        }
        drop(state);
        self.shared.dirty.notify_one();
    }

    /// Fetch while the player is still logging in. Orphaned logins expire in a minute.
    pub async fn pre_login(&self, id: Uuid) -> bool {
        let mut updates = self.shared.updated.subscribe();
        self.track(id, false);
        timeout(self.shared.config.join_timeout, async {
            loop {
                if self.subject(id).is_some() {
                    return true;
                }
                {
                    let state = self.shared.read();
                    if state.closed
                        || state
                            .players
                            .get(&id)
                            .is_none_or(|p| p.refused.is_some() && p.refused == state.version)
                    {
                        return false;
                    }
                }
                if updates.changed().await.is_err() {
                    return false;
                }
            }
        })
        .await
        .unwrap_or(false)
    }

    /// Keep a player's snapshot up to date until leave.
    pub fn joined(&self, id: Uuid) {
        self.track(id, true);
    }
    pub fn leave(&self, id: Uuid) {
        self.shared.write().players.remove(&id);
        self.shared.updated.send_replace(());
    }

    pub fn subject(&self, id: Uuid) -> Option<Arc<Subject>> {
        let state = self.shared.read();
        let (version, subject) = state.players.get(&id)?.snapshot.as_ref()?;
        let valid = if state.available() {
            state.version == Some(*version)
        } else {
            self.shared.config.offline_policy == Offline::LastSnapshot
        };
        valid.then(|| subject.clone())
    }

    pub fn scoped(&self, mut contexts: ContextSet) -> ContextSet {
        contexts.scope(&self.config().server, self.config().group.as_deref());
        contexts
    }

    pub fn check(&self, id: Uuid, node: &str, contexts: &ContextSet) -> Option<bool> {
        match self.subject(id) {
            Some(data) => data.check(node, &self.scoped(contexts.clone()), unix_now()),
            None => Some(false),
        }
    }

    pub fn metadata(&self, id: Uuid, contexts: &ContextSet) -> Option<Metadata> {
        Some(
            self.subject(id)?
                .metadata(&self.scoped(contexts.clone()), unix_now()),
        )
    }

    fn connection(&self) -> io::Result<quinn::Connection> {
        self.shared
            .read()
            .connection
            .clone()
            .ok_or_else(|| io::Error::new(io::ErrorKind::NotConnected, "Rift is offline"))
    }

    /// Only configured calculator keys are sent to the proxy. Recompute the values before
    /// every renewal. The lease lasts 12 seconds and an empty report clears it immediately.
    pub async fn report_contexts(&self, id: Uuid, active: &ContextSet) -> io::Result<bool> {
        let keys = &self.config().report_contexts;
        if keys.is_empty() {
            return Err(invalid("report_contexts is disabled"));
        }
        request(
            &self.connection()?,
            "rift.perms.context",
            json!({"uuid": id, "contexts": active.report(keys)}),
            self.config().request_timeout,
        )
        .await
    }

    /// One request with no implicit retry. A timeout does not determine the write's outcome.
    pub async fn command(&self, actor: Option<Uuid>, line: &str) -> io::Result<CommandReply> {
        let connection = self.connection()?;
        let mut body = json!({"line":line});
        if let Some(actor) = actor {
            body["actor"] = json!(actor);
        }
        let reply = request(
            &connection,
            "rift.perms.command",
            body,
            self.config().request_timeout,
        )
        .await?;
        self.shared.dirty.notify_one();
        Ok(reply)
    }

    pub fn close(&self) {
        self.worker.0.abort();
        {
            let mut state = self.shared.write();
            state.closed = true;
            state.players.clear();
        }
        self.shared.offline();
    }
}
