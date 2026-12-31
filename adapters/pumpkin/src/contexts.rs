//! Active contexts for a player: the reserved keys the adapter fills from
//! Pumpkin's player state, plus custom keys from registered calculators.
//!
//! Everything here is generic over the player type so it is tested without
//! a server; the plugin instantiates it with `Arc<Player>`.

use std::{
    panic::{AssertUnwindSafe, catch_unwind},
    sync::{Arc, PoisonError, RwLock},
};

use crate::ContextSet;
use pumpkin_util::GameMode;
use rift_permissions::context::RESERVED;

/// What the adapter reads from a Pumpkin player for the reserved contexts.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PlayerState<'a> {
    /// The world folder name (`world`, `world_nether`, ...).
    pub world: &'a str,
    /// The dimension type, such as `minecraft:the_nether`.
    pub dimension: &'a str,
    pub gamemode: GameMode,
}

/// The `gamemode` context value: `survival`, `creative`, `adventure` or
/// `spectator`, as the proxy and the Paper adapter spell it.
pub const fn gamemode_name(mode: GameMode) -> &'static str {
    match mode {
        GameMode::Survival => "survival",
        GameMode::Creative => "creative",
        GameMode::Adventure => "adventure",
        GameMode::Spectator => "spectator",
    }
}

/// The reserved contexts for a player on this backend, with `group` when
/// the backend is an instance of a service group. A value the context
/// syntax refuses (a world folder containing `=`, say) is left out rather
/// than failing the check.
pub fn add_base_contexts(
    set: &mut ContextSet,
    server: &str,
    group: Option<&str>,
    state: &PlayerState<'_>,
) {
    for (key, value) in [
        ("server", Some(server)),
        ("group", group),
        ("world", Some(state.world)),
        ("dimension", Some(state.dimension)),
        ("gamemode", Some(gamemode_name(state.gamemode))),
    ] {
        let Some(value) = value else { continue };
        if let Err(error) = set.insert(key, value) {
            log::debug!("rift-permissions: leaving out context {key}: {error}");
        }
    }
}

/// Whether `key` is one the adapter fills itself.
fn reserved(key: &str) -> bool {
    RESERVED
        .iter()
        .any(|reserved| reserved.eq_ignore_ascii_case(key))
}

/// A custom context calculator: returns `(key, value)` pairs for a player.
/// Runs on every permission check, on the thread doing the check, so it must
/// be cheap and must not block.
pub type CalculatorFn<P> = dyn Fn(&P) -> Vec<(String, String)> + Send + Sync;

struct Entry<P> {
    id: u64,
    name: String,
    calculate: Arc<CalculatorFn<P>>,
}

struct Registry<P> {
    next: u64,
    entries: Vec<Entry<P>>,
}

/// The registered custom context calculators.
pub struct Calculators<P> {
    registry: Arc<RwLock<Registry<P>>>,
}

impl<P> Default for Calculators<P> {
    fn default() -> Self {
        Self {
            registry: Arc::new(RwLock::new(Registry {
                next: 0,
                entries: Vec::new(),
            })),
        }
    }
}

impl<P: 'static> Calculators<P> {
    /// Register `calculate` under `name` (used in log lines) until the
    /// returned handle is dropped.
    pub fn add(&self, name: &str, calculate: Box<CalculatorFn<P>>) -> CalculatorHandle {
        let mut registry = self
            .registry
            .write()
            .unwrap_or_else(PoisonError::into_inner);
        let id = registry.next;
        registry.next += 1;
        registry.entries.push(Entry {
            id,
            name: name.to_owned(),
            calculate: Arc::from(calculate),
        });
        let weak = Arc::downgrade(&self.registry);
        CalculatorHandle(Some(Box::new(move || {
            if let Some(registry) = weak.upgrade() {
                registry
                    .write()
                    .unwrap_or_else(PoisonError::into_inner)
                    .entries
                    .retain(|entry| entry.id != id);
            }
        })))
    }

    /// The custom contexts for `player`: every calculator's pairs, without
    /// reserved keys and invalid pairs. A panicking calculator contributes
    /// nothing.
    pub fn calculate(&self, player: &P) -> ContextSet {
        let calculators: Vec<(String, Arc<CalculatorFn<P>>)> = {
            let registry = self.registry.read().unwrap_or_else(PoisonError::into_inner);
            if registry.entries.is_empty() {
                return ContextSet::new();
            }
            registry
                .entries
                .iter()
                .map(|entry| (entry.name.clone(), entry.calculate.clone()))
                .collect()
        };
        let mut set = ContextSet::new();
        for (name, calculate) in calculators {
            let Ok(pairs) = catch_unwind(AssertUnwindSafe(|| calculate(player))) else {
                log::error!("rift-permissions: context calculator {name} panicked");
                continue;
            };
            for (key, value) in pairs {
                if reserved(&key) {
                    log::debug!(
                        "rift-permissions: calculator {name} returned reserved context {key} (ignored)"
                    );
                } else if let Err(error) = set.insert(&key, &value) {
                    log::debug!("rift-permissions: calculator {name}: {error}");
                }
            }
        }
        set
    }
}

/// A registered calculator. Dropping it unregisters the calculator; call
/// [`forget`](Self::forget) to keep it for the rest of the process.
#[must_use = "dropping a CalculatorHandle unregisters the calculator at once"]
pub struct CalculatorHandle(Option<Box<dyn FnOnce() + Send + Sync>>);

impl CalculatorHandle {
    /// Keep the calculator registered for as long as the adapter runs.
    pub fn forget(mut self) {
        self.0 = None;
    }
}

impl Drop for CalculatorHandle {
    fn drop(&mut self) {
        if let Some(remove) = self.0.take() {
            remove();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn calculators_cannot_replace_player_state() {
        let calculators = Calculators::<u32>::default();
        let region = calculators.add(
            "regions",
            Box::new(|id| {
                vec![
                    ("ReGioN".into(), format!("r{id}")),
                    ("WORLD".into(), "spoofed".into()),
                    ("bad key".into(), "x".into()),
                ]
            }),
        );
        let broken = calculators.add("broken", Box::new(|_| panic!("calculator bug")));
        let mut set = calculators.calculate(&7);
        let state = PlayerState {
            world: "World_Nether",
            dimension: "minecraft:the_nether",
            gamemode: GameMode::Creative,
        };
        add_base_contexts(&mut set, "Survival-1", Some("Lobby"), &state);
        assert!(set.contains("world", "world_nether"));
        assert!(!set.contains("world", "spoofed"));
        assert!(set.contains("dimension", "minecraft:the_nether"));
        assert!(set.contains("gamemode", "creative"));
        assert!(set.contains("server", "survival-1"));
        assert!(set.contains("group", "lobby"));
        assert!(set.contains("region", "r7"));
        drop(region);
        drop(broken);
        assert_eq!(calculators.calculate(&7), ContextSet::new());
    }
}
