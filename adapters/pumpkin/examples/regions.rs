//! A second native plugin that consumes the provider's service. Build with
//! --no-default-features --features pumpkin-api --example regions so only
//! this plugin exports an entry point.
#![cfg(not(feature = "plugin"))]

use pumpkin::{
    plugin::{
        BoxFuture, Context, EventHandler, EventPriority, PLUGIN_API_VERSION, Plugin, PluginFuture,
        PluginMetadata, player::player_join::PlayerJoinEvent,
    },
    server::Server,
};
use rift_permissions_pumpkin::{CalculatorHandle, service};
use std::sync::{Arc, LazyLock, Mutex, Weak};

#[unsafe(no_mangle)]
pub static PUMPKIN_API_VERSION: u32 = PLUGIN_API_VERSION;

#[unsafe(no_mangle)]
pub static METADATA: LazyLock<PluginMetadata> = LazyLock::new(|| PluginMetadata {
    name: "rift-example-regions".into(),
    version: env!("CARGO_PKG_VERSION").into(),
    description: "Supply a spawn region to Rift permissions".into(),
    authors: vec![],
    dependencies: vec![],
    permissions: vec![],
});

#[unsafe(no_mangle)]
pub fn plugin() -> Box<dyn Plugin> {
    Box::new(Regions::default())
}

#[derive(Default)]
struct Regions {
    registration: Arc<Mutex<Option<CalculatorHandle>>>,
}

impl Plugin for Regions {
    fn on_load(&self, context: Arc<Context>) -> PluginFuture<'_, Result<(), String>> {
        // The permission plugin may still be loading. Resolve its service on first join.
        context.register_event::<PlayerJoinEvent, _>(
            Arc::new(Register {
                context: Arc::downgrade(&context),
                registration: self.registration.clone(),
            }),
            EventPriority::Normal,
            true,
        );
        Box::pin(std::future::ready(Ok(())))
    }

    fn on_unload(&self, _context: Arc<Context>) -> PluginFuture<'_, Result<(), String>> {
        self.registration.lock().unwrap().take();
        Box::pin(std::future::ready(Ok(())))
    }
}

struct Register {
    context: Weak<Context>,
    registration: Arc<Mutex<Option<CalculatorHandle>>>,
}

impl EventHandler<PlayerJoinEvent> for Register {
    fn handle_blocking<'a>(
        &'a self,
        _server: &'a Arc<Server>,
        _event: &'a mut PlayerJoinEvent,
    ) -> BoxFuture<'a, ()> {
        Box::pin(async move {
            if self.registration.lock().unwrap().is_some() {
                return;
            }
            let Some(context) = self.context.upgrade() else {
                return;
            };
            let Some(permissions) = service(&context).await else {
                return;
            };
            self.registration.lock().unwrap().get_or_insert_with(|| {
                permissions.add_context_calculator(
                    "regions",
                    Box::new(|player| {
                        let spawn = player.world().get_spawn_location().0;
                        let pos = player.position();
                        let dx = pos.x - f64::from(spawn.0.x);
                        let dz = pos.z - f64::from(spawn.0.z);
                        let region = if dx.hypot(dz) <= 128.0 {
                            "spawn"
                        } else {
                            "wild"
                        };
                        vec![("region".into(), region.into())]
                    }),
                )
            });
        })
    }
}
