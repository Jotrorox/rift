//! The Pumpkin plugin: the exported entry points, the event handlers,
//! `/perms`, and the backend behind [`RiftPermissionsService`].
//!
//! Everything that touches the network runs on the plugin's own tokio
//! runtime. A native plugin links its own copy of tokio, whose timers and
//! sockets do not work on the server's runtime, so futures that need them are
//! spawned there and only their `JoinHandle`s (which work on any executor)
//! are awaited from Pumpkin's tasks.

use std::{
    io,
    sync::{Arc, LazyLock, Mutex, MutexGuard, PoisonError, RwLock},
    time::Duration,
};

use pumpkin::{
    command::{
        CommandSender,
        argument_builder::{ArgumentBuilder, CommandArgumentBuilder, argument, command},
        argument_types::core::string::StringArgumentType,
        context::command_context::CommandContext,
        node::{CommandExecutor, CommandExecutorResult},
    },
    entity::player::Player,
    plugin::{
        BoxFuture as PumpkinFuture, Cancellable, Context, EventHandler, EventPriority,
        PLUGIN_API_VERSION, Plugin, PluginFuture, PluginMetadata,
        player::{
            async_player_pre_login::AsyncPlayerPreLoginEvent, player_join::PlayerJoinEvent,
            player_leave::PlayerLeaveEvent, player_permission_check::PlayerPermissionCheckEvent,
        },
    },
    server::Server,
};
use pumpkin_util::{
    PermissionLvl,
    permission::{Permission, PermissionDefault, PermissionManager},
    text::{TextComponent, color::NamedColor},
};

use crate::{
    Client, Config, ContextSet, Metadata, Subject,
    contexts::{CalculatorFn, CalculatorHandle, Calculators, PlayerState, add_base_contexts},
    logging,
    registry::{self, Registrations},
    service::{
        CommandFuture, PLUGIN_NAME, PumpkinPermissions, RiftPermissionsService, SERVICE_NAME,
    },
    unix_now,
};
use rift_permissions::{
    Applied, Change, ChangeEvent, MetaView, Preview, Tristate, Uuid as Id, wire::GroupInfo,
};
use rift_permissions_client::{BoxFuture, Error, Listener, RiftPermissions};
use tokio::runtime::{Handle, Runtime};
use uuid::Uuid;
/// The permission `/perms` requires on this backend. The proxy additionally
/// checks the verb's `rift.perms.*` node for the player.
pub const PERMS_PERMISSION: &str = "rift:perms";
const PERMS_ARGS: &str = "arguments";
/// Checked by Pumpkin's loader against its own `PLUGIN_API_VERSION`.
#[unsafe(no_mangle)]
pub static PUMPKIN_API_VERSION: u32 = PLUGIN_API_VERSION;

/// Read by Pumpkin's loader before `plugin()` is called.
#[unsafe(no_mangle)]
pub static METADATA: LazyLock<PluginMetadata> = LazyLock::new(|| PluginMetadata {
    name: PLUGIN_NAME.to_owned(),
    version: env!("CARGO_PKG_VERSION").to_owned(),
    authors: Vec::new(),
    description: env!("CARGO_PKG_DESCRIPTION").to_owned(),
    dependencies: Vec::new(),
    permissions: Vec::new(),
});

/// The plugin factory Pumpkin's loader calls.
#[unsafe(no_mangle)]
pub fn plugin() -> Box<dyn Plugin> {
    Box::new(RiftPermissionsPlugin::default())
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The plugin instance Pumpkin holds.
#[derive(Default)]
pub struct RiftPermissionsPlugin {
    running: Mutex<Option<Running>>,
}

struct Running {
    runtime: Runtime,
    backend: Arc<Backend>,
}

impl Plugin for RiftPermissionsPlugin {
    fn on_load(&self, context: Arc<Context>) -> PluginFuture<'_, Result<(), String>> {
        Box::pin(async move {
            self.load(&context).await.inspect_err(|error| {
                log::error!("rift-permissions: not started: {error}");
            })
        })
    }

    fn on_unload(&self, _context: Arc<Context>) -> PluginFuture<'_, Result<(), String>> {
        Box::pin(async move {
            self.unload();
            Ok(())
        })
    }
}

impl RiftPermissionsPlugin {
    async fn load(&self, context: &Arc<Context>) -> Result<(), String> {
        context.init_log();
        logging::install(log::LevelFilter::Info);

        let config = Config::load(&context.get_data_folder()).map_err(|e| e.to_string())?;
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .thread_name("rift-permissions")
            .enable_all()
            .build()
            .map_err(|e| format!("starting the runtime: {e}"))?;

        let client = {
            let _guard = runtime.enter();
            Client::start(config)
        };
        let client = match client {
            Ok(client) => client,
            Err(error) => {
                runtime.shutdown_background();
                return Err(error.to_string());
            }
        };
        let backend = Arc::new(Backend {
            client,
            runtime: runtime.handle().clone(),
            calculators: Calculators::default(),
            permission_manager: context.permission_manager.clone(),
            registrations: RwLock::default(),
            discovered: tokio::sync::Notify::new(),
        });

        // Registered on the manager directly: `Context::register_permission`
        // insists on the `rift-permissions-pumpkin:` namespace.
        let _already = context
            .permission_manager
            .register_permission(Permission::new(
                PERMS_PERMISSION,
                "Use /perms, which the Rift proxy executes",
                PermissionDefault::Op(PermissionLvl::Three),
            ));

        // Pumpkin runs blocking handlers in registration order and does not
        // sort by priority yet; `Highest` documents the intent.
        context.register_event::<PlayerPermissionCheckEvent, _>(
            Arc::new(CheckHandler(backend.clone())),
            EventPriority::Highest,
            true,
        );
        context.register_event::<AsyncPlayerPreLoginEvent, _>(
            Arc::new(PreLoginHandler(backend.clone())),
            EventPriority::Highest,
            true,
        );
        context.register_event::<PlayerJoinEvent, _>(
            Arc::new(JoinHandler(backend.clone())),
            EventPriority::Highest,
            true,
        );
        context.register_event::<PlayerLeaveEvent, _>(
            Arc::new(LeaveHandler(backend.clone())),
            EventPriority::Lowest,
            true,
        );
        context.register_command_with_aliases(
            perms_command(&backend),
            &["rp".to_owned()],
            PERMS_PERMISSION,
        );
        context
            .register_service(
                SERVICE_NAME,
                Arc::new(RiftPermissionsService(backend.clone())),
            )
            .await;

        for player in context.server.get_all_players() {
            backend.client.joined(player.gameprofile.id);
        }
        let cfg = backend.client.config();
        if cfg.register_permissions {
            backend.observe(PERMS_PERMISSION);
            let commands: Vec<String> = context
                .server
                .command_dispatcher
                .load()
                .get_all_commands()
                .keys()
                .map(|name| (*name).to_owned())
                .collect();
            for name in commands {
                for node in registry::command_candidates(&name) {
                    backend.observe(&node);
                }
            }
            runtime.spawn(backend.clone().announce());
        }
        if !cfg.report_contexts.is_empty() {
            runtime.spawn(
                backend
                    .clone()
                    .report_contexts(Arc::downgrade(&context.server)),
            );
        }
        log::info!(
            "Rift permissions started for {} via {} (offline policy {:?})",
            cfg.server,
            cfg.address,
            cfg.offline_policy
        );
        let proxy = &context.server.advanced_config.networking.proxy;
        if !proxy.enabled || !(proxy.velocity.enabled || proxy.bungeecord.enabled) {
            log::warn!(
                "Forwarding is disabled. Pumpkin's offline UUIDs differ from Rift's. Enable matching proxy forwarding before using player permissions."
            );
        } else if proxy.velocity.enabled && proxy.velocity.secret.is_empty() {
            log::warn!("Configure a matching Velocity secret before accepting players.");
        }
        *lock(&self.running) = Some(Running { runtime, backend });
        Ok(())
    }

    fn unload(&self) {
        let Some(Running { runtime, backend }) = lock(&self.running).take() else {
            return;
        };
        backend.client.close();
        drop(backend);
        runtime.shutdown_timeout(Duration::from_secs(2));
        log::info!("Rift permissions stopped");
    }
}

struct Backend {
    client: Client,
    runtime: Handle,
    calculators: Calculators<Arc<Player>>,
    permission_manager: Arc<PermissionManager>,
    registrations: RwLock<Registrations>,
    discovered: tokio::sync::Notify,
}

impl Backend {
    /// Look `node` up in Pumpkin's registry the first time it is seen and
    /// queue it for `rift.perms.register`.
    fn observe(&self, node: &str) {
        let registrations = || {
            self.registrations
                .write()
                .unwrap_or_else(PoisonError::into_inner)
        };
        if self
            .registrations
            .read()
            .unwrap_or_else(PoisonError::into_inner)
            .was_seen(node)
            || registrations().seen(node)
        {
            return;
        }
        let Some(registration) = self
            .permission_manager
            .get_permission(node)
            .and_then(|permission| registry::registration(&permission))
        else {
            return;
        };
        if registrations().add(registration) {
            self.discovered.notify_one();
        }
    }

    async fn announce(self: Arc<Self>) {
        loop {
            self.discovered.notified().await;
            tokio::time::sleep(Duration::from_millis(250)).await;
            if !self
                .client
                .permissions()
                .wait_online(Duration::from_secs(5))
                .await
            {
                self.discovered.notify_one();
                continue;
            }
            let batch = self
                .registrations
                .write()
                .unwrap_or_else(PoisonError::into_inner)
                .take_batch();
            if let Some(batch) = batch
                && let Err(error) = self.client.permissions().register(&batch).await
            {
                log::warn!("Could not announce Pumpkin permissions: {error}");
                self.registrations
                    .write()
                    .unwrap_or_else(PoisonError::into_inner)
                    .mark_dirty();
                tokio::time::sleep(Duration::from_secs(10)).await;
                self.discovered.notify_one();
            }
        }
    }

    /// Periodic fresh calculations are independent of permission check frequency.
    /// Never queue stale context values across a disconnect or a slow report.
    async fn report_contexts(self: Arc<Self>, server: std::sync::Weak<Server>) {
        let mut ticks = tokio::time::interval(Duration::from_secs(4));
        ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        loop {
            ticks.tick().await;
            let Some(server) = server.upgrade() else {
                return;
            };
            if !self.client.is_available() {
                continue;
            }
            let mut reports = tokio::task::JoinSet::new();
            for player in server.get_all_players() {
                if reports.len() >= 16 {
                    reports.join_next().await;
                }
                let id = player.gameprofile.id;
                if !server
                    .get_player_by_uuid(id)
                    .is_some_and(|p| Arc::ptr_eq(&player, &p))
                {
                    continue;
                }
                let active = self.calculators.calculate(&player);
                let client = self.client.clone();
                reports.spawn(async move {
                    if let Err(error) = client.report_contexts(id, &active).await {
                        log::debug!("Rift did not accept the context report for {id}: {error}");
                    }
                });
            }
            while reports.join_next().await.is_some() {}
        }
    }
}

/// Run calls made by other plugins on the provider's Tokio runtime.
struct ServiceClient {
    client: rift_permissions_client::Client,
    runtime: Handle,
}
impl ServiceClient {
    /// Run a client future on the plugin's runtime and await its result from
    /// any executor.
    fn on_runtime<T: Send + 'static>(
        &self,
        future: impl Future<Output = Result<T, Error>> + Send + 'static,
    ) -> BoxFuture<'_, Result<T, Error>> {
        let task = self.runtime.spawn(future);
        Box::pin(async move {
            task.await
                .unwrap_or_else(|error| Err(Error::Transport(io::Error::other(error))))
        })
    }
}

impl RiftPermissions for ServiceClient {
    fn check(&self, uuid: Id, node: &str, contexts: &ContextSet) -> Tristate {
        self.client.check(uuid, node, contexts)
    }

    fn meta(&self, uuid: Id, contexts: &ContextSet) -> Option<MetaView> {
        self.client.meta(uuid, contexts)
    }

    fn primary_group(&self, uuid: Id) -> Option<String> {
        self.client.primary_group(uuid)
    }

    fn groups(&self, uuid: Id, contexts: &ContextSet) -> Vec<String> {
        self.client.groups(uuid, contexts)
    }

    fn group_list(&self) -> Arc<Vec<GroupInfo>> {
        self.client.group_list()
    }

    fn on_change(&self, listener: Box<dyn Fn(&ChangeEvent) + Send + Sync>) -> Listener {
        self.client.on_change(listener)
    }

    fn preview(&self, actor: Option<Id>, change: Change) -> BoxFuture<'_, Result<Preview, Error>> {
        let client = self.client.clone();
        self.on_runtime(async move { client.preview(actor, change).await })
    }

    fn apply_with_reason(
        &self,
        actor: Option<Id>,
        change: Change,
        reason: Option<String>,
    ) -> BoxFuture<'_, Result<Applied, Error>> {
        let client = self.client.clone();
        self.on_runtime(async move { client.apply_with_reason(actor, change, reason).await })
    }

    fn revision(&self) -> u64 {
        self.client.revision()
    }
}

impl PumpkinPermissions for Backend {
    fn permissions(&self) -> Arc<dyn RiftPermissions> {
        Arc::new(ServiceClient {
            client: self.client.permissions().clone(),
            runtime: self.runtime.clone(),
        })
    }

    fn refresh_contexts(&self, player: &Arc<Player>) {
        if !self.client.config().report_contexts.is_empty() {
            let client = self.client.clone();
            let id = player.gameprofile.id;
            let contexts = self.contexts(player);
            self.runtime.spawn(async move {
                if let Err(error) = client.report_contexts(id, &contexts).await {
                    log::debug!("Rift did not accept the context report for {id}: {error}");
                }
            });
        }
    }

    fn is_available(&self) -> bool {
        self.client.is_available()
    }
    fn revision(&self) -> Option<u64> {
        self.client.revision()
    }
    fn subject(&self, id: Uuid) -> Option<Arc<Subject>> {
        self.client.subject(id)
    }

    fn contexts(&self, player: &Arc<Player>) -> ContextSet {
        let world = player.world();
        let player_state = PlayerState {
            world: world.get_world_name(),
            dimension: world.dimension.minecraft_name,
            gamemode: player.gamemode.load(),
        };
        let mut contexts = self.calculators.calculate(player);
        let cfg = self.client.config();
        add_base_contexts(
            &mut contexts,
            &cfg.server,
            cfg.group.as_deref(),
            &player_state,
        );
        contexts
    }

    fn add_context_calculator(
        &self,
        name: &str,
        calculate: Box<CalculatorFn<Arc<Player>>>,
    ) -> CalculatorHandle {
        self.calculators.add(name, calculate)
    }

    fn check_player(&self, player: &Arc<Player>, node: &str) -> Option<bool> {
        match self.subject(player.gameprofile.id) {
            Some(data) => data
                .check(node, &self.contexts(player), unix_now())
                .as_option(),
            None => Some(false),
        }
    }

    fn meta_player(&self, player: &Arc<Player>) -> Option<Metadata> {
        Some(
            self.subject(player.gameprofile.id)?
                .meta(&self.contexts(player), unix_now()),
        )
    }

    fn groups_player(&self, player: &Arc<Player>) -> Vec<String> {
        self.subject(player.gameprofile.id)
            .map(|s| {
                s.groups(&self.contexts(player), unix_now())
                    .into_iter()
                    .map(str::to_owned)
                    .collect()
            })
            .unwrap_or_default()
    }

    fn command(&self, actor: Option<Uuid>, line: String) -> CommandFuture {
        let client = self.client.clone();
        let work = self
            .runtime
            .spawn(async move { client.command(actor, &line).await });
        Box::pin(async move { work.await.map_err(io::Error::other)? })
    }
}

/// Blocking callbacks run in event order. Permission checks use only local state.
struct CheckHandler(Arc<Backend>);

impl EventHandler<PlayerPermissionCheckEvent> for CheckHandler {
    fn handle_blocking<'a>(
        &'a self,
        _server: &'a Arc<Server>,
        event: &'a mut PlayerPermissionCheckEvent,
    ) -> PumpkinFuture<'a, ()> {
        if self.0.client.config().register_permissions {
            self.0.observe(&event.permission);
        }
        if let Some(value) = self.0.check_player(&event.player, &event.permission) {
            event.result = value;
        }
        Box::pin(std::future::ready(()))
    }
}

struct PreLoginHandler(Arc<Backend>);

impl EventHandler<AsyncPlayerPreLoginEvent> for PreLoginHandler {
    fn handle_blocking<'a>(
        &'a self,
        _server: &'a Arc<Server>,
        event: &'a mut AsyncPlayerPreLoginEvent,
    ) -> PumpkinFuture<'a, ()> {
        let id = event.player_uuid;
        Box::pin(async move {
            if !event.cancelled() {
                let client = self.0.client.clone();
                let _ = self
                    .0
                    .runtime
                    .spawn(async move { client.pre_login(id).await })
                    .await;
            }
        })
    }
}

struct JoinHandler(Arc<Backend>);

impl EventHandler<PlayerJoinEvent> for JoinHandler {
    fn handle_blocking<'a>(
        &'a self,
        _server: &'a Arc<Server>,
        event: &'a mut PlayerJoinEvent,
    ) -> PumpkinFuture<'a, ()> {
        self.0.client.joined(event.player.gameprofile.id);
        Box::pin(std::future::ready(()))
    }
}

struct LeaveHandler(Arc<Backend>);

impl EventHandler<PlayerLeaveEvent> for LeaveHandler {
    fn handle_blocking<'a>(
        &'a self,
        _server: &'a Arc<Server>,
        event: &'a mut PlayerLeaveEvent,
    ) -> PumpkinFuture<'a, ()> {
        self.0.client.leave(event.player.gameprofile.id);
        Box::pin(std::future::ready(()))
    }
}

/// `/perms [arguments...]`, forwarded to the proxy.
fn perms_command(backend: &Arc<Backend>) -> CommandArgumentBuilder {
    command("perms", "Manage Rift permissions (executed by the proxy)")
        .executes(PermsCommand {
            backend: backend.clone(),
            with_args: false,
        })
        .then(
            argument(PERMS_ARGS, StringArgumentType::GreedyPhrase).executes(PermsCommand {
                backend: backend.clone(),
                with_args: true,
            }),
        )
}

struct PermsCommand {
    backend: Arc<Backend>,
    with_args: bool,
}

fn command_args(line: &str) -> Vec<String> {
    // The proxy parses quoted command lines itself. Preserve repeated spaces inside quotes.
    if line.contains('"') {
        vec![line.to_owned()]
    } else {
        line.split_ascii_whitespace().map(str::to_owned).collect()
    }
}

fn reply_component(reply: rift_permissions::wire::CommandArgsReply) -> TextComponent {
    reply
        .component
        .and_then(|json| serde_json::from_value(json).ok())
        .unwrap_or_else(|| {
            let text = TextComponent::text(reply.text);
            if reply.accepted {
                text
            } else {
                text.color_named(NamedColor::Red)
            }
        })
}

impl CommandExecutor for PermsCommand {
    fn execute(&self, context: &CommandContext) -> CommandExecutorResult {
        let args = if self.with_args {
            command_args(StringArgumentType::get(context, PERMS_ARGS)?)
        } else {
            Vec::new()
        };
        let source = context.source.clone();
        let actor = match &source.output {
            CommandSender::Player(player) => Some(player.gameprofile.id),
            CommandSender::Console => None,
            _ => {
                source.send_error(TextComponent::text(
                    "/perms can only be used by players and the console",
                ));
                return Ok(0);
            }
        };

        let client = self.backend.client.clone();
        self.backend.runtime.spawn(async move {
            let message = match client.command_args(actor, args).await {
                Ok(reply) => reply_component(reply),
                Err(error) => TextComponent::text(format!(
                    "Rift permissions request failed ({error}). Verify the result before retrying."
                ))
                .color_named(NamedColor::Red),
            };
            source.send_message(message);
        });
        Ok(1)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn command_arguments_keep_quoted_values_intact() {
        assert_eq!(
            command_args("check   Builder fly"),
            ["check", "Builder", "fly"]
        );
        let quoted = r#"user Builder meta set title "First  Last""#;
        assert_eq!(command_args(quoted), [quoted]);
    }

    #[test]
    fn proxy_replies_use_adventure_with_a_plain_fallback() {
        let mut reply = rift_permissions::wire::CommandArgsReply {
            revision: 3,
            accepted: true,
            text: "Plain".to_owned(),
            component: Some(serde_json::json!({"text":"Rich","color":"green"})),
        };
        assert_eq!(reply_component(reply.clone()).get_text(), "Rich");
        reply.component = Some(serde_json::json!({"text":"Invalid","color":7}));
        assert_eq!(reply_component(reply).get_text(), "Plain");
    }

    #[test]
    fn exports_match_pumpkins_loader() {
        assert_eq!(PUMPKIN_API_VERSION, PLUGIN_API_VERSION);
        assert_eq!(METADATA.name, "rift-permissions-pumpkin");
        assert!(METADATA.dependencies.is_empty());
        assert!(METADATA.permissions.is_empty());
    }
}
