//! A typed service for other native Pumpkin plugins. Calls go through a
//! trait object so networking always runs on the provider's Tokio runtime.
use crate::{CalculatorFn, CalculatorHandle, CommandReply, ContextSet, Metadata, Subject};
use pumpkin::{
    entity::player::Player,
    plugin::{Context, Payload},
};
use std::{any::Any, io, ops::Deref, pin::Pin, sync::Arc};
use uuid::Uuid;

/// The plugin's name, as Pumpkin reports it (`plugins/data/<name>`).
pub const PLUGIN_NAME: &str = env!("CARGO_PKG_NAME");

/// The name the service is registered under with `Context::register_service`.
pub const SERVICE_NAME: &str = "rift-permissions";

/// Pumpkin downcasts services by this name, so it carries the crate version:
/// a plugin built against another version of this crate gets `None` from
/// `get_service` instead of a type with a different layout.
const SERVICE_TYPE: &str = concat!(
    "rift_permissions_pumpkin::RiftPermissionsService@",
    env!("CARGO_PKG_VERSION")
);

pub type CommandFuture = Pin<Box<dyn Future<Output = io::Result<CommandReply>> + Send>>;

/// Local permission checks, typed changes and proxy commands.
pub trait PumpkinPermissions: Send + Sync {
    /// Typed updates and listeners run on the provider's runtime.
    fn permissions(&self) -> Arc<dyn rift_permissions_client::RiftPermissions>;
    fn is_available(&self) -> bool;
    fn revision(&self) -> Option<u64>;
    fn subject(&self, id: Uuid) -> Option<Arc<Subject>>;
    fn contexts(&self, player: &Arc<Player>) -> ContextSet;
    /// Recompute and report custom contexts immediately.
    fn refresh_contexts(&self, player: &Arc<Player>);
    /// None delegates the decision to Pumpkin's own permission defaults.
    fn check_player(&self, player: &Arc<Player>, node: &str) -> Option<bool>;
    fn meta_player(&self, player: &Arc<Player>) -> Option<Metadata>;
    fn groups_player(&self, player: &Arc<Player>) -> Vec<String>;
    /// Keep the returned handle until this calculator should be removed.
    fn add_context_calculator(
        &self,
        name: &str,
        calculate: Box<CalculatorFn<Arc<Player>>>,
    ) -> CalculatorHandle;
    /// Forward one command line, without the /perms prefix. None requires
    /// a control principal and executes with console privileges.
    fn command(&self, actor: Option<Uuid>, line: String) -> CommandFuture;
}

/// Obtain this service from [service] once the provider has loaded.
pub struct RiftPermissionsService(pub(crate) Arc<dyn PumpkinPermissions>);

impl Deref for RiftPermissionsService {
    type Target = dyn PumpkinPermissions;
    fn deref(&self) -> &Self::Target {
        self.0.as_ref()
    }
}

impl Payload for RiftPermissionsService {
    fn get_name_static() -> &'static str {
        SERVICE_TYPE
    }

    fn get_name(&self) -> &'static str {
        SERVICE_TYPE
    }

    fn as_any(&self) -> &dyn Any {
        self
    }

    fn as_any_mut(&mut self) -> &mut dyn Any {
        self
    }
}

/// The service, once this plugin has loaded. `None` when it is not
/// installed, failed to load (for example without a configuration), was
/// built from another version of this crate, or has not started loading yet:
/// Pumpkin does not order native plugins, so look it up lazily (on first use
/// or first player join) rather than only in your `on_load`.
pub async fn service(context: &Context) -> Option<Arc<RiftPermissionsService>> {
    context
        .plugin_manager
        .wait_for_plugin(PLUGIN_NAME)
        .await
        .ok()?;
    context
        .get_service::<RiftPermissionsService>(SERVICE_NAME)
        .await
}
