//! Rift permissions as a native Pumpkin plugin and a standalone QUIC client.
mod config;
mod subject;
pub use config::{Config, Offline};
pub use subject::{ContextSet, Metadata, Subject};
mod bus;
mod client;
pub use client::{Client, CommandReply, unix_now};

#[cfg(feature = "pumpkin-api")]
mod contexts;
#[cfg(feature = "pumpkin-api")]
mod service;
#[cfg(feature = "pumpkin-api")]
pub use contexts::{
    CalculatorFn, CalculatorHandle, Calculators, PlayerState, add_base_contexts, gamemode_name,
};
#[cfg(feature = "pumpkin-api")]
pub use service::{
    CommandFuture, PLUGIN_NAME, PumpkinPermissions, RiftPermissionsService, SERVICE_NAME, service,
};

#[cfg(feature = "plugin")]
mod logging;
#[cfg(feature = "plugin")]
mod plugin;
#[cfg(feature = "plugin")]
pub use plugin::{PERMS_PERMISSION, RiftPermissionsPlugin};
