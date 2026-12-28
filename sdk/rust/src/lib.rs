//! Build a Rift WebAssembly component by implementing [`Plugin`] and
//! invoking [`export!`] once in a Rust `cdylib` crate.
//!
//! ```no_run
//! use rift_plugin::{Action, CommandSpec, Context, Hook, Plugin, Registration};
//!
//! #[derive(Default)]
//! struct Greeter;
//!
//! impl Plugin for Greeter {
//!     fn init(&mut self, _: &str) -> Result<Registration, String> {
//!         Ok(Registration::new()
//!             .command(CommandSpec::new("greet").alias("hi"))
//!             .hook(Hook::Command))
//!     }
//!
//!     fn command(&mut self, ctx: Context) -> Action {
//!         Action::message(format!("Hi, {}!", ctx.name))
//!     }
//! }
//!
//! rift_plugin::export!(Greeter);
//! ```
//!
//! Build with `cargo build --release --target wasm32-wasip2`. This crate
//! generates bindings directly from the repository's `rift:plugin@0.3.0`
//! WIT contract. Rust packages the WASI component during linking.
//!
//! # State
//!
//! Each instance owns a [`Default`] value of your type. Rift serializes
//! callbacks and passes that value to each hook as `&mut self`. Your
//! [`Plugin::init`] can validate settings with [`config()`], register
//! commands, create timers and subscribe to the bus. With `hot_reload = true`,
//! [`Plugin::reload`] receives new settings on the same instance. A background
//! instance starts with [`Plugin::work_init`] and has its own state.
//!
//! # Hooks
//!
//! List required callbacks in [`Registration::hooks`]. An empty list
//! enables ordinary hooks. Chat, kick, HTTP and event require explicit
//! registration. Menu, dialog and job responses are automatic.
//!
//! Strings convert to literal [`Text`]. Use [`text::mini`] for markup,
//! [`text::message`] for catalogue keys and [`menu::Menu`] for interactive
//! screens. See `docs/plugins-rust.md` for the running example.

#![warn(missing_docs)]

// Public so the export macro can name these generated types. The host
// services below expose the subset currently implemented by Rift.
#[doc(hidden)]
#[allow(missing_docs, clippy::all)]
pub mod bindings {
    wit_bindgen::generate!({
        path: "../../wit",
        world: "rift:plugin/core@0.3.0",
        pub_export_macro: true,
        export_macro_name: "__export_rift_plugin",
        default_bindings_module: "rift_plugin::bindings",
        generate_all,
    });
}

pub use bindings::rift::plugin::types::{
    BossBarSpec, BusMessage, ChatAttempt, ChatKind, CommandSpec, Connection, Context,
    DialogResponse, Hook, HttpRequest, HttpResponse, Level, Ping, PlayerInfo, PlayerRecord,
    ProfileProperty, Registration, RiftEvent, RouteDecision, StatusOverride, SuggestKind,
    Suggestion, Text, TitleSpec,
};

/// The answer to a decision hook: the contract's `decision` variant.
///
/// Each hook accepts a subset; an answer outside it counts as a failed call:
/// - `login`, `before_transfer`, `chat`: `Continue`, [`deny`](Action::deny)
/// - `initial_server`, `kick`: `Continue`, [`deny`](Action::deny),
///   [`server`](Action::server)
/// - `command`: `Continue`, [`message`](Action::message),
///   [`server`](Action::server), [`queue`](Action::queue), `LeaveQueue`
pub type Action = bindings::rift::plugin::types::Decision;

pub mod menu;

use serde::de::DeserializeOwned;

/// A Rift plugin. Implement the hooks you need and pass the type to
/// [`export!`].
///
/// The instance is created with [`Default`] before [`Plugin::init`]; see the
/// [crate documentation](crate#state) for how state is kept.
#[allow(unused_variables)]
pub trait Plugin: Default + 'static {
    /// Called once per instance with the plugin's configuration as JSON
    /// (`{}` without one). Create timers and bus subscriptions here.
    fn init(&mut self, config: &str) -> Result<Registration, String> {
        Ok(Registration::new())
    }

    /// Apply a change to `config_json` on this instance with `hot_reload = true`.
    /// Validate the complete new settings before changing state. Returning
    /// `Err` rejects the configuration. The default rejects hot reloads.
    fn reload(&mut self, config: &str) -> Result<(), String> {
        Err("hot reload requires an implementation of Plugin::reload".into())
    }

    /// The instance is about to be dropped.
    fn shutdown(&mut self, reason: &str) {}

    /// Override backend selection for a new connection.
    fn route(&mut self, connection: Connection) -> RouteDecision {
        RouteDecision::Default
    }

    /// A player authenticated. Accepts `continue` and `deny`.
    fn login(&mut self, ctx: Context) -> Action {
        Action::Continue
    }

    /// Choose the first backend. Accepts `continue`, `deny` and `server`.
    fn initial_server(&mut self, ctx: Context) -> Action {
        Action::Continue
    }

    /// A transfer is about to happen. Accepts `continue` and `deny`.
    fn before_transfer(&mut self, ctx: Context) -> Action {
        Action::Continue
    }

    /// A registered command ran; `ctx.command` is its name, also when an
    /// alias was typed, and `ctx.args` the text after it. Accepts
    /// `continue`, `message`, `server`, `queue` and `leave-queue`.
    ///
    /// When [`CommandSpec::console`] is enabled, `ctx.console` identifies an
    /// operator invocation. The actor is in `ctx.name`, the UUID is empty
    /// and a message is shown to the operator.
    fn command(&mut self, ctx: Context) -> Action {
        Action::Continue
    }

    /// Complete an argument of a command registered with
    /// [`SuggestKind::Dynamic`]. Return up to 1024 entries of 1 to 256
    /// UTF-8 bytes, each with an optional [`Suggestion::tooltip`].
    /// Rift sends the first 100 distinct prefix matches.
    fn suggest(&mut self, ctx: Context) -> Vec<Suggestion> {
        Vec::new()
    }

    /// A server-list ping; return the fields to replace.
    fn status(&mut self, ping: Ping) -> Option<StatusOverride> {
        None
    }

    /// Named requests under `/api/plugins/NAME` carry the suffix and no headers.
    /// Web extensions receive the full `/ext` path and filtered headers. Return
    /// `None` to pass a web request on or give a 404 for a named request.
    fn http(&mut self, request: HttpRequest) -> Option<HttpResponse> {
        None
    }

    /// A player sent a chat message, or a command that neither Rift nor a
    /// plugin owns, and the backend has not seen it yet. Accepts `continue`,
    /// which lets it through unchanged, and `deny`, which drops it and shows
    /// the player the text.
    ///
    /// Register [`Hook::Chat`] explicitly. For a command, `attempt.ctx.command`
    /// is the root name and `attempt.ctx.args` contains the arguments.
    fn chat(&mut self, attempt: ChatAttempt) -> Action {
        Action::Continue
    }

    /// A backend kicked a player in play: `ctx.server` is the backend and
    /// `ctx.reason` its reason without formatting. `continue` leaves it to
    /// `network.on_kick`, `deny` disconnects the player with the text and
    /// `server` moves them there.
    ///
    /// Delivered only when [`Registration::hooks`] lists [`Hook::Kick`].
    fn kick(&mut self, ctx: Context) -> Action {
        Action::Continue
    }

    /// A player joined.
    fn join(&mut self, ctx: Context) {}

    /// A transfer finished (see `ctx.success`).
    fn after_transfer(&mut self, ctx: Context) {}

    /// A session closed (see `ctx.reason`).
    fn disconnect(&mut self, ctx: Context) {}

    /// A message arrived on a subscription made with [`bus::subscribe`].
    fn message(&mut self, message: BusMessage) {}

    /// A timer made with [`timers::every`] or [`timers::after`] fired.
    fn timer(&mut self, handle: u64) {}

    /// A Rift event (`rift.events.*`).
    fn event(&mut self, event: RiftEvent) {}

    /// A player clicked a plugin action of a dialog this plugin showed with
    /// [`players::show_dialog`]. Delivered without being listed in
    /// [`Registration::hooks`].
    fn dialog(&mut self, response: DialogResponse) {}

    /// A player clicked, typed in or left a menu this plugin showed with
    /// [`players::show_menu`]; [`MenuEvent::kind`](menu::MenuEvent::kind)
    /// says which. Every menu that was shown ends with exactly one
    /// [`MenuKind::Close`](menu::MenuKind::Close). Delivered without being
    /// listed in [`Registration::hooks`].
    fn menu(&mut self, event: menu::MenuEvent) {}

    /// A job started with [`background::run`] finished: `handle` is the one
    /// `run` returned and `outcome` what [`Plugin::work`] returned on the
    /// worker, or why the job failed. Delivered without being listed in
    /// [`Registration::hooks`].
    fn job_done(&mut self, handle: u64, outcome: Result<Vec<u8>, String>) {}

    /// Background workers only: called once per worker before its first
    /// job, with the plugin's configuration as JSON. Hot reloads update the
    /// primary. Workers retain these settings until they restart.
    ///
    /// A worker is a separate instance of the component. `self` is a fresh
    /// [`Default`] value that only `work_init` and [`Plugin::work`] ever
    /// see; [`Plugin::init`] is never called on it.
    fn work_init(&mut self, config: &str) -> Result<(), String> {
        Ok(())
    }

    /// Background workers only: one job queued with [`background::run`].
    /// It may block; the plugin's hooks keep running meanwhile. The result
    /// reaches [`Plugin::job_done`] on the plugin's main instance.
    fn work(&mut self, payload: Vec<u8>) -> Result<Vec<u8>, String> {
        Err("this plugin has no background work".into())
    }
}

/// Exports a [`Plugin`] implementation as the component's
/// `rift:plugin/handler` interface. Use it exactly once per plugin crate.
///
/// ```no_run
/// #[derive(Default)]
/// struct MyPlugin;
/// impl rift_plugin::Plugin for MyPlugin {}
/// rift_plugin::export!(MyPlugin);
/// ```
#[macro_export]
macro_rules! export {
    ($plugin:ty) => {
        #[doc(hidden)]
        type __RiftPluginExport = $crate::__private::Adapter<$plugin>;
        $crate::bindings::__export_rift_plugin!(__RiftPluginExport with_types_in $crate::bindings);
    };
}

/// Decodes the JSON configuration `init`, `reload` and `work_init` receive.
///
/// The host passes `{}` when the plugin has no configuration, so mark
/// optional fields with `#[serde(default)]`.
pub fn config<T: DeserializeOwned>(json: &str) -> Result<T, String> {
    serde_json::from_str(json).map_err(|error| format!("invalid plugin configuration: {error}"))
}

impl Text {
    /// Plain text of 1..=1024 bytes, shown exactly as written. The same as
    /// converting a `&str` or `String`.
    pub fn plain(text: impl Into<String>) -> Self {
        Self::Plain(text.into())
    }

    /// A JSON text component of at most 32 KiB that is already JSON text.
    /// The [`text`] builders and [`serde_json::Value`] convert into this
    /// with `into()`.
    pub fn json(json: impl Into<String>) -> Self {
        Self::Json(json.into())
    }
}

impl From<&str> for Text {
    /// [`Text::Plain`].
    fn from(text: &str) -> Self {
        Self::Plain(text.to_owned())
    }
}

impl From<String> for Text {
    /// [`Text::Plain`].
    fn from(text: String) -> Self {
        Self::Plain(text)
    }
}

impl From<&String> for Text {
    /// [`Text::Plain`].
    fn from(text: &String) -> Self {
        Self::Plain(text.clone())
    }
}

impl From<serde_json::Value> for Text {
    /// [`Text::Json`]: the value is a JSON text component.
    fn from(component: serde_json::Value) -> Self {
        Self::Json(component.to_string())
    }
}

impl From<&serde_json::Value> for Text {
    /// [`Text::Json`]: the value is a JSON text component.
    fn from(component: &serde_json::Value) -> Self {
        Self::Json(component.to_string())
    }
}

impl PartialEq for Text {
    fn eq(&self, other: &Self) -> bool {
        match (self, other) {
            (Self::Plain(a), Self::Plain(b)) | (Self::Json(a), Self::Json(b)) => a == b,
            _ => false,
        }
    }
}

impl Registration {
    /// No commands and the default set of hooks, excluding [`Hook::Chat`],
    /// [`Hook::Kick`], [`Hook::Http`] and [`Hook::Event`].
    pub fn new() -> Self {
        Self {
            commands: Vec::new(),
            hooks: Vec::new(),
        }
    }

    /// Registers a command.
    pub fn command(mut self, command: CommandSpec) -> Self {
        self.commands.push(command);
        self
    }

    /// Asks for one more hook to be delivered.
    pub fn hook(mut self, hook: Hook) -> Self {
        self.hooks.push(hook);
        self
    }

    /// Asks for these hooks to be delivered.
    pub fn hooks(mut self, hooks: impl IntoIterator<Item = Hook>) -> Self {
        self.hooks.extend(hooks);
        self
    }
}

impl Default for Registration {
    fn default() -> Self {
        Self::new()
    }
}

impl CommandSpec {
    /// A command without aliases, permission node or suggestions, for
    /// players only. Without a permission every player may see and run it.
    ///
    /// Names use 1 to 32 bytes of `a-z0-9_-`, starting with a letter
    /// or digit. Built-in command names are reserved.
    pub fn new(name: impl Into<String>) -> Self {
        Self {
            name: name.into(),
            aliases: Vec::new(),
            permission: String::new(),
            suggest: SuggestKind::None,
            console: false,
        }
    }

    /// Another name for the command, written like the name. A command has
    /// at most 16; the hooks always see the name in `ctx.command`.
    pub fn alias(mut self, alias: impl Into<String>) -> Self {
        self.aliases.push(alias.into());
        self
    }

    /// More names for the command; see [`CommandSpec::alias`].
    pub fn aliases<S: Into<String>>(mut self, aliases: impl IntoIterator<Item = S>) -> Self {
        self.aliases.extend(aliases.into_iter().map(Into::into));
        self
    }

    /// The permission node a player needs to see and run the command. An
    /// empty node opens the command to every player.
    pub fn permission(mut self, node: impl Into<String>) -> Self {
        self.permission = node.into();
        self
    }

    /// How the command's arguments are completed.
    pub fn suggest(mut self, kind: SuggestKind) -> Self {
        self.suggest = kind;
        self
    }

    /// Operators may run the command from the console (`rift admin plugins
    /// run`); [`Plugin::command`] then sees `ctx.console`.
    pub fn console(mut self) -> Self {
        self.console = true;
        self
    }
}

impl Action {
    /// `deny(reason)`: refuse, and show the player the reason.
    pub fn deny(reason: impl Into<Text>) -> Self {
        Self::Deny(reason.into())
    }

    /// `message(text)`: reply to whoever ran a command.
    pub fn message(text: impl Into<Text>) -> Self {
        Self::Message(text.into())
    }

    /// `server(name)`: send the player to a backend.
    pub fn server(name: impl Into<String>) -> Self {
        Self::Server(name.into())
    }

    /// `queue(name)`: put the player into the queue for a backend.
    pub fn queue(name: impl Into<String>) -> Self {
        Self::Queue(name.into())
    }
}

impl PartialEq for Action {
    fn eq(&self, other: &Self) -> bool {
        match (self, other) {
            (Self::Continue, Self::Continue) | (Self::LeaveQueue, Self::LeaveQueue) => true,
            (Self::Deny(a), Self::Deny(b)) | (Self::Message(a), Self::Message(b)) => a == b,
            (Self::Server(a), Self::Server(b)) | (Self::Queue(a), Self::Queue(b)) => a == b,
            _ => false,
        }
    }
}

impl DialogResponse {
    /// The player's input values, decoded from `values_json`. They come from
    /// the client: validate them like any player input.
    pub fn values<T: DeserializeOwned>(&self) -> Result<T, String> {
        serde_json::from_str(&self.values_json)
            .map_err(|error| format!("invalid dialog values: {error}"))
    }

    /// The action's `payload` or `additions`, as the plugin wrote it; `None`
    /// when it had none.
    pub fn payload<T: DeserializeOwned>(&self) -> Result<Option<T>, String> {
        self.payload_json
            .as_deref()
            .map(serde_json::from_str)
            .transpose()
            .map_err(|error| format!("invalid dialog payload: {error}"))
    }
}

impl Suggestion {
    /// A suggestion without a tooltip.
    pub fn new(text: impl Into<String>) -> Self {
        Self {
            text: text.into(),
            tooltip: None,
        }
    }

    /// Attach up to 256 bytes of literal text or 32 KiB of component JSON.
    pub fn tooltip(mut self, tooltip: impl Into<Text>) -> Self {
        self.tooltip = Some(tooltip.into());
        self
    }
}

impl Default for StatusOverride {
    /// Replaces nothing. Set the fields to replace:
    ///
    /// ```
    /// use rift_plugin::{StatusOverride, text};
    ///
    /// let status = StatusOverride {
    ///     motd: Some(text::mini("<gold>Rift</gold>\n<gray>Now with plugins").into()),
    ///     max_players: Some(500),
    ///     ..Default::default()
    /// };
    /// ```
    fn default() -> Self {
        Self {
            motd: None,
            version: None,
            protocol: None,
            online: None,
            max_players: None,
            sample: None,
            favicon: None,
        }
    }
}

impl TitleSpec {
    /// A title with the vanilla times (10 ticks fade in, 70 stay, 20 fade
    /// out).
    pub fn new(title: impl Into<Text>) -> Self {
        Self {
            title: Some(title.into()),
            subtitle: None,
            fade_in: 10,
            stay: 70,
            fade_out: 20,
        }
    }

    /// Only a subtitle, with the vanilla times: the title above it stays
    /// empty.
    pub fn subtitle_only(subtitle: impl Into<Text>) -> Self {
        Self {
            title: None,
            subtitle: Some(subtitle.into()),
            fade_in: 10,
            stay: 70,
            fade_out: 20,
        }
    }

    /// The subtitle.
    pub fn subtitle(mut self, subtitle: impl Into<Text>) -> Self {
        self.subtitle = Some(subtitle.into());
        self
    }

    /// Fade-in, stay and fade-out times in ticks.
    pub fn times(mut self, fade_in: i32, stay: i32, fade_out: i32) -> Self {
        self.fade_in = fade_in;
        self.stay = stay;
        self.fade_out = fade_out;
        self
    }
}

/// Access joined players by name, UUID or connection ID. Check the
/// `visible_to` permission before sharing a hidden player's details.
/// Authenticated sessions include profile properties and their optional
/// signatures in `PlayerInfo`. Look up remembered players
/// with [`players::lookup`] or [`players::search`]. A preference saved by
/// [`players::set_language`] overrides the reported client locale.
///
/// Functions that display text accept strings, [`text`] builders or
/// a [`serde_json::Value`] containing a JSON component.
pub mod players {
    use crate::Text;
    use crate::bindings::rift::plugin::players as host;
    pub use host::{
        boss_bar, clear_dialog, close_menu, dialog, get, list, lookup, menu, names, search,
        set_language, title, transfer,
    };

    /// Send a chat message to a player.
    pub fn message(target: &str, text: impl Into<Text>) -> Result<bool, String> {
        host::message(target, &text.into())
    }

    /// Show text above a player's hotbar.
    pub fn action_bar(target: &str, text: impl Into<Text>) -> Result<bool, String> {
        host::action_bar(target, &text.into())
    }

    /// Disconnect a player with a reason.
    pub fn kick(target: &str, reason: impl Into<Text>) -> Result<bool, String> {
        host::kick(target, &reason.into())
    }

    /// Send a chat message to every player. Returns how many received it.
    pub fn broadcast(text: impl Into<Text>) -> Result<u32, String> {
        host::broadcast(&text.into())
    }

    /// Replace a player's tab-list header and footer. Both `None` restores
    /// the configured tab list.
    ///
    /// ```no_run
    /// use rift_plugin::{players, text};
    ///
    /// players::tab_list("Steve", Some(text::mini("<gold>Rift").into()), Some("Have fun".into())).ok();
    /// players::tab_list("Steve", None, None).ok();
    /// ```
    pub fn tab_list(
        target: &str,
        header: Option<Text>,
        footer: Option<Text>,
    ) -> Result<bool, String> {
        host::tab_list(target, header.as_ref(), footer.as_ref())
    }

    /// Show a dialog in the vanilla JSON format (Minecraft 1.21.6+). Returns
    /// false when the player is offline, older than 1.21.6 or has too many
    /// undelivered actions; an invalid dialog is an error.
    pub fn show_dialog(target: &str, dialog: &serde_json::Value) -> Result<bool, String> {
        self::dialog(target, &dialog.to_string())
    }

    /// Show an inventory menu (Minecraft 1.12+), or redraw the open menu
    /// with the same id in place. Its events come back to
    /// [`Plugin::menu`](crate::Plugin::menu). Returns false when the player
    /// is offline, older than 1.12 or has too many undelivered actions; an
    /// invalid menu is an error. [`menu`] takes the menu as JSON text.
    pub fn show_menu(target: &str, menu: &crate::menu::Menu) -> Result<bool, String> {
        self::menu(target, &menu.to_json()?)
    }

    /// Change part of this plugin's menu `id`, if the player still has it
    /// open. Returns as [`show_menu`] does; an invalid patch is an error.
    pub fn update_menu(
        target: &str,
        id: &str,
        patch: &crate::menu::MenuPatch,
    ) -> Result<bool, String> {
        host::update_menu(target, id, &patch.to_json()?)
    }

    /// [`update_menu`] with the patch as JSON text.
    pub fn update_menu_json(target: &str, id: &str, patch_json: &str) -> Result<bool, String> {
        host::update_menu(target, id, patch_json)
    }

    // `close_menu(target, Some(id))` closes this plugin's menu `id`;
    // `close_menu(target, None)` closes whatever Rift menu is open.
}

/// The component’s private, persistent key-value store.
pub mod store {
    pub use crate::bindings::rift::plugin::store::{delete, get, increment, list, set};
    use serde::Serialize;
    use serde::de::DeserializeOwned;

    /// Reads a JSON-encoded entry.
    pub fn get_json<T: DeserializeOwned>(namespace: &str, key: &str) -> Result<Option<T>, String> {
        match get(namespace, key)? {
            Some(bytes) => serde_json::from_slice(&bytes)
                .map(Some)
                .map_err(|error| format!("invalid JSON in {namespace}/{key}: {error}")),
            None => Ok(None),
        }
    }

    /// Writes an entry as JSON.
    pub fn set_json<T: Serialize + ?Sized>(
        namespace: &str,
        key: &str,
        value: &T,
    ) -> Result<(), String> {
        let bytes = serde_json::to_vec(value).map_err(|error| error.to_string())?;
        set(namespace, key, &bytes)
    }
}

/// Read and update permission nodes, group membership and user metadata.
/// Use player UUIDs. Expiries are absolute Unix seconds or `None` for
/// permanent entries. Passing `None` as the value to `set` or `set_meta`
/// removes the direct entry and resumes normal inheritance. Mutations
/// require explicit grants in the component allowlist.
pub mod permissions {
    pub use crate::bindings::rift::plugin::permissions::{
        add_group, groups, has, list_groups, meta, remove_group, set, set_meta,
    };

    /// The meta key that makes a player visible only to viewers holding the
    /// node in its value (see docs/permissions.md, "Visibility").
    pub const VISIBLE_TO: &str = "rift.visible-to";
}

/// The message bus. Subscriptions deliver to [`Plugin::message`].
/// Grant `bus.request` and `bus.stream-publish` explicitly when used.
/// Both calls share the remaining hook or job budget. Rift reserves at
/// least 100 ms to return and finish guest work. Give `request` a timeout
/// of 1 through 60000 ms and use a separate responder on the primary.
/// Each plugin can hold up to 256 subscriptions.
pub mod bus {
    use crate::BusMessage;
    pub use crate::bindings::rift::plugin::bus::{
        publish, request, stream_publish, subscribe, unsubscribe,
    };

    /// Publishes `payload` to the message's reply subject. Returns `None`
    /// when the message has none, otherwise how many subscribers received it.
    pub fn reply(message: &BusMessage, payload: &[u8]) -> Result<Option<u32>, String> {
        match &message.reply {
            Some(subject) => publish(subject, payload, None).map(Some),
            None => Ok(None),
        }
    }
}

/// Managed server operations and template downloads. With an explicit
/// `servers.control` grant, pass `"{}"` for `status`, `nodes`, `servers`,
/// `groups` or `templates`. The control payload accepts up to 8 KiB of JSON.
/// Console and HTTP operators need the `servers` permission to list nodes.
/// Mutations require the action's own grant.
pub mod servers {
    pub use crate::bindings::rift::plugin::servers::{
        control, create, download, remove, start, stop,
    };
}

/// Timers fire through [`Plugin::timer`] with the
/// returned handle.
pub mod timers {
    pub use crate::bindings::rift::plugin::timers::{after, cancel, every};
}

/// Queue a job with [`background::run`]. A separate instance receives
/// it in [`Plugin::work`] and sends the result to [`Plugin::job_done`].
/// Enable `components.NAME.background` in the proxy configuration.
///
/// To use the result in a player decision, reserve a ticket with
/// [`background::defer`] and store it under the job handle. In
/// [`Plugin::job_done`], remove the ticket and call [`background::resolve`]
/// before the original decision deadline.
pub mod background {
    use crate::Action;
    use crate::bindings::rift::plugin::background as host;
    pub use host::{defer, is_worker, run};

    /// Submit the answer to a deferred hook. Returns `false` if no
    /// decision is waiting for this ticket.
    pub fn resolve(ticket: u64, action: Action) -> Result<bool, String> {
        host::resolve(ticket, &action)
    }
}

/// Plugin metadata and clocks. `api` is the `rift:plugin` version the host
/// implements, such as `0.3.0`.
pub mod meta {
    pub use crate::bindings::rift::plugin::meta::{api, clock, name, time, version};
}

/// Rift's component log. Call [`log::install`] during initialization to
/// forward Rust log macros to the host. Include `log.log` in the import
/// allowlist if using either the macros or the direct logging function.
pub mod log {
    pub use crate::bindings::rift::plugin::log::log;
    #[doc(no_inline)]
    pub use ::log::{debug, error, info, trace, warn};

    use crate::Level;

    struct HostLogger;

    static LOGGER: HostLogger = HostLogger;

    impl ::log::Log for HostLogger {
        fn enabled(&self, _metadata: &::log::Metadata) -> bool {
            true
        }

        fn log(&self, record: &::log::Record) {
            let level = match record.level() {
                ::log::Level::Trace => Level::Trace,
                ::log::Level::Debug => Level::Debug,
                ::log::Level::Info => Level::Info,
                ::log::Level::Warn => Level::Warn,
                ::log::Level::Error => Level::Error,
            };
            match record.args().as_str() {
                Some(message) => log(level, message),
                None => log(level, &record.args().to_string()),
            }
        }

        fn flush(&self) {}
    }

    /// Installs the host logger once. Later calls do nothing, so a plugin may
    /// lower the level with `log::set_max_level` in `init`.
    pub fn install() {
        if ::log::set_logger(&LOGGER).is_ok() {
            ::log::set_max_level(::log::LevelFilter::Trace);
        }
    }
}

/// Build text for host calls, commands, menus and other components.
/// [`text::mini`] formats markup with literal arguments. [`text::legacy`]
/// accepts legacy codes and [`text::message`] uses the proxy catalogue.
/// [`text::Component`] builds vanilla JSON for client-side features.
/// All builders convert to [`Text`] and [`serde_json::Value`].
pub mod text {
    use crate::bindings::rift::plugin::text as host;
    use serde_json::{Map, Value};
    use std::fmt;

    /// The JSON text component `text` becomes, with markup, legacy codes and
    /// messages resolved, in `language` (such as `de` or `de_de`) or the
    /// default. Plain text becomes a JSON string. An invalid text or
    /// language is an error.
    ///
    /// ```no_run
    /// use rift_plugin::text;
    ///
    /// // {"color":"red","text":"Hi"}
    /// let red = text::render(text::mini("<red>Hi"), None)?;
    /// // The plugin's own message `greeting`, in German.
    /// let words = text::plain(text::message("greeting"), Some("de"))?;
    /// # let _ = (red, words);
    /// # Ok::<(), String>(())
    /// ```
    pub fn render(text: impl Into<crate::Text>, language: Option<&str>) -> Result<String, String> {
        host::render(&text.into(), language)
    }

    /// The words of `text` without formatting, with messages resolved in
    /// `language` or the default; see [`render`].
    pub fn plain(text: impl Into<crate::Text>, language: Option<&str>) -> Result<String, String> {
        host::plain(&text.into(), language)
    }

    /// `text` with `§` codes, for surfaces that only take strings; see
    /// [`render`].
    pub fn to_legacy(
        text: impl Into<crate::Text>,
        language: Option<&str>,
    ) -> Result<String, String> {
        host::to_legacy(&text.into(), language)
    }

    /// Resolve text in the selected language and convert it to Rift markup.
    pub fn to_mini(text: impl Into<crate::Text>, language: Option<&str>) -> Result<String, String> {
        host::to_mini(&text.into(), language)
    }

    /// Rift markup, such as `<gold>Hi <player>!`. Add arguments with [`Mini::arg`].
    pub fn mini(markup: impl Into<String>) -> Mini {
        Mini {
            markup: markup.into(),
            args: Map::new(),
        }
    }

    /// `text` escaped so it can be spliced into markup: every `\` becomes
    /// `\\` and every `<` becomes `\<`. Nothing else changes.
    ///
    /// ```
    /// use rift_plugin::text;
    ///
    /// assert_eq!(text::escape("a < b"), "a \\< b");
    /// assert_eq!(text::escape("<red>\\"), "\\<red>\\\\");
    /// ```
    ///
    /// An argument ([`Mini::arg`]) is never parsed and needs no escaping.
    pub fn escape(text: &str) -> String {
        let mut out = String::with_capacity(text.len());
        for c in text.chars() {
            if c == '<' || c == '\\' {
                out.push('\\');
            }
            out.push(c);
        }
        out
    }

    /// Markup with named arguments; see [`mini`].
    #[derive(Debug, Clone, PartialEq)]
    pub struct Mini {
        markup: String,
        args: Map<String, Value>,
    }

    impl Mini {
        /// `<name>` shows `text` exactly as written: it is never parsed, so
        /// a player name cannot add tags.
        pub fn arg(mut self, name: impl Into<String>, text: impl Into<String>) -> Self {
            self.args.insert(name.into(), Value::String(text.into()));
            self
        }

        /// The authoring object as JSON.
        pub fn to_value(&self) -> Value {
            let mut object = Map::new();
            object.insert("mini".into(), Value::String(self.markup.clone()));
            if !self.args.is_empty() {
                object.insert("args".into(), Value::Object(self.args.clone()));
            }
            Value::Object(object)
        }
    }

    /// Lookup a message by key in the proxy's text catalogue.
    /// Rift chooses a translation for each player at delivery.
    ///
    /// ```
    /// use rift_plugin::text;
    ///
    /// let invited = text::message("invited").arg("from", "Alex");
    /// assert_eq!(
    ///     invited.to_string(),
    ///     r#"{"args":{"from":"Alex"},"message":"invited"}"#
    /// );
    /// ```
    pub fn message(key: impl Into<String>) -> Message {
        Message {
            key: key.into(),
            args: Map::new(),
        }
    }

    /// A message with named arguments; see [`message`].
    #[derive(Debug, Clone, PartialEq)]
    pub struct Message {
        key: String,
        args: Map<String, Value>,
    }

    impl Message {
        /// `name` shows `text` exactly as written: it is never parsed.
        pub fn arg(mut self, name: impl Into<String>, text: impl Into<String>) -> Self {
            self.args.insert(name.into(), Value::String(text.into()));
            self
        }

        /// The authoring object as JSON.
        pub fn to_value(&self) -> Value {
            let mut object = Map::new();
            object.insert("message".into(), Value::String(self.key.clone()));
            if !self.args.is_empty() {
                object.insert("args".into(), Value::Object(self.args.clone()));
            }
            Value::Object(object)
        }
    }

    /// Legacy formatting with `&` and `§` codes, including `&#rrggbb`.
    pub fn legacy(text: impl Into<String>) -> Legacy {
        Legacy { text: text.into() }
    }

    /// Legacy codes. See [`legacy`].
    #[derive(Debug, Clone, PartialEq)]
    pub struct Legacy {
        text: String,
    }

    impl Legacy {
        /// The authoring object as JSON.
        pub fn to_value(&self) -> Value {
            let mut object = Map::new();
            object.insert("legacy".into(), Value::String(self.text.clone()));
            Value::Object(object)
        }
    }

    /// A JSON text component, built field by field.
    ///
    /// ```
    /// use rift_plugin::text::Component;
    ///
    /// let invite = Component::text("Alex invited you. ")
    ///     .extra(Component::text("[Accept]").color("green").bold().run_command("/party accept Alex"));
    /// assert_eq!(
    ///     serde_json::Value::from(invite),
    ///     serde_json::json!({
    ///         "text": "Alex invited you. ",
    ///         "extra": [{
    ///             "text": "[Accept]", "color": "green", "bold": true,
    ///             "click_event": {"action": "run_command", "command": "/party accept Alex"},
    ///         }],
    ///     })
    /// );
    /// ```
    #[derive(Debug, Clone, PartialEq)]
    pub struct Component(Map<String, Value>);

    impl Component {
        /// A component showing `text`.
        pub fn text(text: impl Into<String>) -> Self {
            Self(Map::new()).field("text", text.into())
        }

        /// A translation the client looks up by `key`, such as
        /// `multiplayer.player.joined`. Add arguments with
        /// [`Component::with`] and a fallback with [`Component::fallback`].
        ///
        /// ```
        /// use rift_plugin::text::Component;
        ///
        /// let joined = Component::translate("multiplayer.player.joined")
        ///     .with(Component::text("Alex").color("yellow"))
        ///     .fallback("Alex joined");
        /// assert_eq!(
        ///     serde_json::Value::from(joined),
        ///     serde_json::json!({
        ///         "translate": "multiplayer.player.joined",
        ///         "with": [{"text": "Alex", "color": "yellow"}],
        ///         "fallback": "Alex joined",
        ///     })
        /// );
        /// ```
        pub fn translate(key: impl Into<String>) -> Self {
            Self(Map::new()).field("translate", key.into())
        }

        /// Appends an argument of a [`Component::translate`]: a
        /// [`Component`], an authoring object or a string shown as written.
        pub fn with(self, argument: impl Into<Value>) -> Self {
            self.push("with", argument.into())
        }

        /// The text a client shows when it has no translation for the key.
        pub fn fallback(self, text: impl Into<String>) -> Self {
            self.field("fallback", text.into())
        }

        /// The key the player bound to `key`, such as `key.jump`.
        pub fn keybind(key: impl Into<String>) -> Self {
            Self(Map::new()).field("keybind", key.into())
        }

        /// A sprite from the blocks atlas, such as `item/diamond`. Choose
        /// another atlas with [`Component::atlas`]. Clients before 1.21.9
        /// do not show it.
        pub fn sprite(sprite: impl Into<String>) -> Self {
            Self(Map::new())
                .field("object", "atlas")
                .field("sprite", sprite.into())
        }

        /// The atlas of a [`Component::sprite`], such as `minecraft:gui`.
        pub fn atlas(self, atlas: impl Into<String>) -> Self {
            self.field("atlas", atlas.into())
        }

        /// The head of the player called `name`. Clients before 1.21.9 do
        /// not show it.
        ///
        /// ```
        /// use rift_plugin::text::Component;
        ///
        /// assert_eq!(
        ///     serde_json::Value::from(Component::head("Alex").hat(false)),
        ///     serde_json::json!({"object": "player", "player": {"name": "Alex"}, "hat": false})
        /// );
        /// ```
        pub fn head(name: impl Into<String>) -> Self {
            let mut player = Map::new();
            player.insert("name".into(), Value::String(name.into()));
            Self(Map::new())
                .field("object", "player")
                .field("player", Value::Object(player))
        }

        /// Whether a [`Component::head`] shows the hat layer (it does unless
        /// set to `false`).
        pub fn hat(self, shown: bool) -> Self {
            self.field("hat", shown)
        }

        /// A colour name such as `red` or `#ff8800`.
        pub fn color(self, color: impl Into<String>) -> Self {
            self.field("color", color.into())
        }

        /// Bold text.
        pub fn bold(self) -> Self {
            self.field("bold", true)
        }

        /// Italic text.
        pub fn italic(self) -> Self {
            self.field("italic", true)
        }

        /// Underlined text.
        pub fn underlined(self) -> Self {
            self.field("underlined", true)
        }

        /// Struck-through text.
        pub fn strikethrough(self) -> Self {
            self.field("strikethrough", true)
        }

        /// Obfuscated (scrambling) text.
        pub fn obfuscated(self) -> Self {
            self.field("obfuscated", true)
        }

        /// Turns a decoration (`bold`, `italic`, `underlined`,
        /// `strikethrough` or `obfuscated`) on or off. Off overrides what a
        /// parent component sets: `decoration("italic", false)`.
        pub fn decoration(self, name: &str, on: bool) -> Self {
            self.field(name, on)
        }

        /// The font, such as `minecraft:uniform`.
        pub fn font(self, font: impl Into<String>) -> Self {
            self.field("font", font.into())
        }

        /// A text shadow in `color` (`#rrggbb`) with `opacity` from 0 to 1,
        /// as `<shadow:#rrggbb:opacity>` writes it. An opacity of 0 hides
        /// the shadow. A color that is not `#rrggbb` makes Rift reject the
        /// component at the call.
        ///
        /// ```
        /// use rift_plugin::text::Component;
        ///
        /// let value = serde_json::Value::from(Component::text("x").shadow("#ff0000", 0.25));
        /// assert_eq!(value["shadow_color"], 0x40ff0000);
        /// ```
        pub fn shadow(self, color: &str, opacity: f64) -> Self {
            match shadow_color(color, opacity) {
                Some(argb) => self.field("shadow_color", argb),
                None => self.field("shadow_color", color),
            }
        }

        fn click(self, action: &str, key: &str, value: impl Into<String>) -> Self {
            let mut click = Map::new();
            click.insert("action".into(), Value::String(action.into()));
            click.insert(key.into(), Value::String(value.into()));
            self.field("click_event", Value::Object(click))
        }

        /// A click runs `command` (with its leading `/`) as the player.
        pub fn run_command(self, command: impl Into<String>) -> Self {
            self.click("run_command", "command", command)
        }

        /// A click puts `command` into the player's chat box.
        pub fn suggest_command(self, command: impl Into<String>) -> Self {
            self.click("suggest_command", "command", command)
        }

        /// A click opens `url` (`http` or `https`) after a confirmation.
        pub fn open_url(self, url: impl Into<String>) -> Self {
            self.click("open_url", "url", url)
        }

        /// A click copies `text` to the clipboard.
        pub fn copy_to_clipboard(self, text: impl Into<String>) -> Self {
            self.click("copy_to_clipboard", "value", text)
        }

        /// A click turns a book to `page`, counting from 1.
        pub fn change_page(self, page: u32) -> Self {
            let mut click = Map::new();
            click.insert("action".into(), Value::String("change_page".into()));
            click.insert("page".into(), Value::from(page));
            self.field("click_event", Value::Object(click))
        }

        /// Hover text shown as written.
        pub fn hover_text(self, text: impl Into<String>) -> Self {
            self.hover(Value::String(text.into()))
        }

        /// Hover text as another [`Component`] or a literal string.
        pub fn hover(self, component: impl Into<Value>) -> Self {
            let mut hover = Map::new();
            hover.insert("action".into(), Value::String("show_text".into()));
            hover.insert("value".into(), component.into());
            self.field("hover_event", Value::Object(hover))
        }

        /// Hover shows `count` of the item `id`, such as `minecraft:diamond`.
        pub fn hover_item(self, id: impl Into<String>, count: u32) -> Self {
            let mut hover = Map::new();
            hover.insert("action".into(), Value::String("show_item".into()));
            hover.insert("id".into(), Value::String(id.into()));
            hover.insert("count".into(), Value::from(count));
            self.field("hover_event", Value::Object(hover))
        }

        /// Hover shows the entity of type `kind`, such as `minecraft:pig`,
        /// with `uuid` in its hyphenated form.
        pub fn hover_entity(self, kind: impl Into<String>, uuid: impl Into<String>) -> Self {
            let mut hover = Map::new();
            hover.insert("action".into(), Value::String("show_entity".into()));
            hover.insert("id".into(), Value::String(kind.into()));
            hover.insert("uuid".into(), Value::String(uuid.into()));
            self.field("hover_event", Value::Object(hover))
        }

        /// [`Component::hover_entity`] with a name: a [`Component`], an
        /// authoring object or a string shown as written.
        pub fn hover_entity_named(
            self,
            kind: impl Into<String>,
            uuid: impl Into<String>,
            name: impl Into<Value>,
        ) -> Self {
            let mut this = self.hover_entity(kind, uuid);
            if let Some(Value::Object(hover)) = this.0.get_mut("hover_event") {
                hover.insert("name".into(), name.into());
            }
            this
        }

        /// Text inserted into the chat box on shift-click.
        pub fn insertion(self, text: impl Into<String>) -> Self {
            self.field("insertion", text.into())
        }

        /// Append a [`Component`] or a string. Children inherit the parent style.
        pub fn extra(self, child: impl Into<Value>) -> Self {
            self.push("extra", child.into())
        }

        fn push(mut self, key: &str, item: Value) -> Self {
            match self.0.get_mut(key) {
                Some(Value::Array(items)) => items.push(item),
                _ => {
                    self.0.insert(key.into(), Value::Array(vec![item]));
                }
            }
            self
        }

        /// Sets any other field to any JSON value, such as
        /// `field("insertion", "text")` or a field newer than this SDK.
        pub fn field(mut self, key: impl Into<String>, value: impl Into<Value>) -> Self {
            self.0.insert(key.into(), value.into());
            self
        }

        /// The component as JSON.
        pub fn to_value(&self) -> Value {
            Value::Object(self.0.clone())
        }
    }

    /// The ARGB integer vanilla stores for a shadow, or `None` when `color`
    /// is not `#rrggbb`. The same arithmetic as the host's `<shadow>` tag.
    fn shadow_color(color: &str, opacity: f64) -> Option<i64> {
        let hex = color.strip_prefix('#')?;
        if hex.len() != 6 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
            return None;
        }
        let rgb = u32::from_str_radix(hex, 16).ok()?;
        let opacity = if opacity.is_nan() {
            0.0
        } else {
            opacity.clamp(0.0, 1.0)
        };
        let alpha = (opacity * 255.0 + 0.5) as u32;
        // Vanilla stores ARGB as a signed int.
        Some(i64::from(((alpha << 24) | rgb) as i32))
    }

    macro_rules! json_text {
        ($($builder:ty),*) => {$(
            impl fmt::Display for $builder {
                /// The JSON text.
                fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                    fmt::Display::fmt(&self.to_value(), f)
                }
            }

            impl From<$builder> for Value {
                fn from(builder: $builder) -> Value {
                    builder.to_value()
                }
            }

            impl From<$builder> for crate::Text {
                /// [`Text::Json`](crate::Text::Json) with the builder's JSON.
                fn from(builder: $builder) -> crate::Text {
                    crate::Text::Json(builder.to_string())
                }
            }

            impl From<&$builder> for crate::Text {
                /// [`Text::Json`](crate::Text::Json) with the builder's JSON.
                fn from(builder: &$builder) -> crate::Text {
                    crate::Text::Json(builder.to_string())
                }
            }
        )*};
    }

    json_text!(Mini, Message, Legacy, Component);
}

#[doc(hidden)]
pub mod __private {
    use crate::bindings::exports::rift::plugin::handler::Guest;
    use crate::*;
    use std::any::Any;
    use std::cell::RefCell;
    use std::marker::PhantomData;

    thread_local! {
        static INSTANCE: RefCell<Option<Box<dyn Any>>> = const { RefCell::new(None) };
    }

    /// Runs `f` on the instance, creating it first when there is none: a
    /// background worker never sees `init`.
    fn with<P: Plugin, R>(f: impl FnOnce(&mut P) -> R) -> R {
        INSTANCE.with(|slot| {
            let mut slot = slot.borrow_mut();
            let plugin = slot
                .get_or_insert_with(|| Box::new(P::default()))
                .downcast_mut::<P>()
                .expect("one plugin type per component");
            f(plugin)
        })
    }

    /// Connects a [`Plugin`] to the generated `Guest` trait.
    pub struct Adapter<P>(PhantomData<P>);

    impl<P: Plugin> Guest for Adapter<P> {
        fn init(config_json: String) -> Result<Registration, String> {
            INSTANCE.with(|slot| *slot.borrow_mut() = Some(Box::new(P::default())));
            with(|p: &mut P| p.init(&config_json))
        }

        fn reload(config_json: String) -> Result<(), String> {
            with(|p: &mut P| p.reload(&config_json))
        }

        fn shutdown(reason: String) {
            with(|p: &mut P| p.shutdown(&reason));
            let instance = INSTANCE.with(|slot| slot.borrow_mut().take());
            drop(instance);
        }

        fn route(connection: Connection) -> RouteDecision {
            with(|p: &mut P| p.route(connection))
        }

        fn login(ctx: Context) -> Action {
            with(|p: &mut P| p.login(ctx))
        }

        fn initial_server(ctx: Context) -> Action {
            with(|p: &mut P| p.initial_server(ctx))
        }

        fn before_transfer(ctx: Context) -> Action {
            with(|p: &mut P| p.before_transfer(ctx))
        }

        fn command(ctx: Context) -> Action {
            with(|p: &mut P| p.command(ctx))
        }

        fn suggest(ctx: Context) -> Vec<Suggestion> {
            with(|p: &mut P| p.suggest(ctx))
        }

        fn status(ping: Ping) -> Option<StatusOverride> {
            with(|p: &mut P| p.status(ping))
        }

        fn http(request: HttpRequest) -> Option<HttpResponse> {
            with(|p: &mut P| p.http(request))
        }

        fn chat(attempt: ChatAttempt) -> Action {
            with(|p: &mut P| p.chat(attempt))
        }

        fn kick(ctx: Context) -> Action {
            with(|p: &mut P| p.kick(ctx))
        }

        fn join(ctx: Context) {
            with(|p: &mut P| p.join(ctx))
        }

        fn after_transfer(ctx: Context) {
            with(|p: &mut P| p.after_transfer(ctx))
        }

        fn disconnect(ctx: Context) {
            with(|p: &mut P| p.disconnect(ctx))
        }

        fn message(message: BusMessage) {
            with(|p: &mut P| p.message(message))
        }

        fn timer(handle: u64) {
            with(|p: &mut P| p.timer(handle))
        }

        fn event(event: RiftEvent) {
            with(|p: &mut P| p.event(event))
        }

        fn dialog(response: DialogResponse) {
            with(|p: &mut P| p.dialog(response))
        }

        fn menu(event: menu::MenuEvent) {
            with(|p: &mut P| p.menu(event))
        }

        fn job_done(handle: u64, outcome: Result<Vec<u8>, String>) {
            with(|p: &mut P| p.job_done(handle, outcome))
        }

        fn work_init(config_json: String) -> Result<(), String> {
            with(|p: &mut P| p.work_init(&config_json))
        }

        fn work(payload: Vec<u8>) -> Result<Vec<u8>, String> {
            with(|p: &mut P| p.work(payload))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn reload_dispatches_to_the_live_plugin_and_propagates_errors() {
        use crate::bindings::exports::rift::plugin::handler::Guest;

        #[derive(Default)]
        struct Example(String);

        impl Plugin for Example {
            fn init(&mut self, settings: &str) -> Result<Registration, String> {
                self.0 = settings.into();
                Ok(Registration::new())
            }

            fn reload(&mut self, settings: &str) -> Result<(), String> {
                if settings == "{}" {
                    return Err("missing name".into());
                }
                assert_eq!(self.0, r#"{"name":"old"}"#);
                self.0 = settings.into();
                Ok(())
            }

            fn shutdown(&mut self, _: &str) {
                assert_eq!(self.0, r#"{"name":"new"}"#);
            }
        }

        type Adapter = crate::__private::Adapter<Example>;
        Adapter::init(r#"{"name":"old"}"#.into()).unwrap();
        Adapter::reload(r#"{"name":"new"}"#.into()).unwrap();
        assert_eq!(Adapter::reload("{}".into()).unwrap_err(), "missing name");
        Adapter::shutdown("stop".into());
    }

    #[test]
    fn default_reload_rejects_settings_changes() {
        #[derive(Default)]
        struct Example;
        impl Plugin for Example {}

        assert!(Example.reload("{}").unwrap_err().contains("Plugin::reload"));
    }

    #[test]
    fn adapter_owns_a_fresh_instance_per_lifecycle() {
        use crate::bindings::exports::rift::plugin::handler::Guest;

        #[derive(Default)]
        struct Worker(Vec<u8>);

        impl Plugin for Worker {
            fn work_init(&mut self, settings: &str) -> Result<(), String> {
                assert!(self.0.is_empty());
                self.0 = config(settings)?;
                Ok(())
            }

            fn work(&mut self, payload: Vec<u8>) -> Result<Vec<u8>, String> {
                self.0.extend(payload);
                Ok(self.0.clone())
            }
        }

        type Adapter = crate::__private::Adapter<Worker>;
        Adapter::work_init("[1]".into()).unwrap();
        assert_eq!(Adapter::work(vec![0, 2]).unwrap(), [1, 0, 2]);
        assert_eq!(Adapter::work(vec![3]).unwrap(), [1, 0, 2, 3]);
        Adapter::shutdown("restart".into());
        Adapter::work_init("[4]".into()).unwrap();
        assert_eq!(Adapter::work(vec![]).unwrap(), [4]);
        Adapter::shutdown("stop".into());
    }

    #[test]
    fn builders_fill_the_wit_records() {
        let registration = Registration::new()
            .command(
                CommandSpec::new("hello")
                    .alias("hi")
                    .aliases(["hey", "yo"])
                    .permission("hello.use")
                    .suggest(SuggestKind::Players)
                    .console(),
            )
            .command(CommandSpec::new("plain"))
            .hooks([Hook::Login, Hook::Command])
            .hook(Hook::Chat);
        let hello = &registration.commands[0];
        assert_eq!(hello.name, "hello");
        assert_eq!(hello.aliases, ["hi", "hey", "yo"]);
        assert_eq!(hello.permission, "hello.use");
        assert!(matches!(hello.suggest, SuggestKind::Players));
        assert!(hello.console);
        let plain = &registration.commands[1];
        assert!(plain.aliases.is_empty() && plain.permission.is_empty() && !plain.console);
        assert!(matches!(plain.suggest, SuggestKind::None));
        assert_eq!(
            registration.hooks,
            vec![Hook::Login, Hook::Command, Hook::Chat]
        );
        assert!(Registration::default().commands.is_empty());
        assert!(Registration::default().hooks.is_empty());
    }

    #[test]
    fn strings_are_plain_and_builders_are_json() {
        assert_eq!(Text::from("<red>hi"), Text::Plain("<red>hi".into()));
        assert_eq!(Text::from(String::from("a")), Text::plain("a"));
        assert_eq!(Text::from(&String::from("a")), Text::plain("a"));
        assert_eq!(
            Text::from(text::mini("<red>x")),
            Text::Json(r#"{"mini":"<red>x"}"#.into())
        );
        assert_eq!(
            Text::from(text::legacy("&cx")),
            Text::json(r#"{"legacy":"&cx"}"#)
        );
        assert_eq!(
            Text::from(&text::Component::text("x").bold()),
            Text::json(r#"{"bold":true,"text":"x"}"#)
        );
        assert_eq!(
            Text::from(json!({"text": "x"})),
            Text::json(r#"{"text":"x"}"#)
        );
        // A JSON string is still JSON text: shown as written by the host.
        assert_eq!(Text::from(&json!("a\"b")), Text::json(r#""a\"b""#));
        assert_ne!(Text::plain("x"), Text::json("x"));
    }

    #[test]
    fn actions_take_any_text() {
        assert_eq!(Action::deny("no"), Action::Deny(Text::Plain("no".into())));
        assert_eq!(
            Action::deny(json!({"text": "Banned", "color": "red"})),
            Action::Deny(Text::Json(r#"{"color":"red","text":"Banned"}"#.into()))
        );
        assert_eq!(
            Action::message(format!("Hi, {}!", "Alex")),
            Action::Message(Text::Plain("Hi, Alex!".into()))
        );
        assert_eq!(
            Action::message(text::mini("<gold>Hi")),
            Action::Message(Text::Json(r#"{"mini":"<gold>Hi"}"#.into()))
        );
        assert_eq!(Action::server("lobby"), Action::Server("lobby".into()));
        assert_eq!(Action::queue("game"), Action::Queue("game".into()));
        assert_ne!(Action::server("a"), Action::queue("a"));
        assert_ne!(Action::deny("a"), Action::message("a"));
        assert_ne!(Action::Continue, Action::LeaveQueue);
    }

    #[test]
    fn titles_suggestions_and_status_take_any_text() {
        let title = TitleSpec::new(text::mini("<red>T"))
            .subtitle("sub")
            .times(1, 2, 3);
        assert_eq!(title.title, Some(Text::json(r#"{"mini":"<red>T"}"#)));
        assert_eq!(title.subtitle, Some(Text::plain("sub")));
        assert_eq!((title.fade_in, title.stay, title.fade_out), (1, 2, 3));
        let plain = TitleSpec::new("T");
        assert_eq!(plain.subtitle, None);
        assert_eq!((plain.fade_in, plain.stay, plain.fade_out), (10, 70, 20));
        let subtitle = TitleSpec::subtitle_only("only").times(0, 20, 0);
        assert_eq!(subtitle.title, None);
        assert_eq!(subtitle.subtitle, Some(Text::plain("only")));
        assert_eq!(subtitle.stay, 20);

        assert_eq!(Suggestion::new("a").tooltip, None);
        assert_eq!(
            Suggestion::new("a").tooltip("tip").tooltip,
            Some(Text::plain("tip"))
        );
        assert_eq!(
            Suggestion::new("a").tooltip(text::legacy("&7tip")).tooltip,
            Some(Text::json(r#"{"legacy":"&7tip"}"#))
        );

        let status = StatusOverride {
            version: Some("Rift".into()),
            sample: Some(vec!["one".into(), text::mini("<green>two").into()]),
            ..Default::default()
        };
        assert_eq!(status.version, Some(Text::plain("Rift")));
        assert_eq!(status.sample.map(|lines| lines.len()), Some(2));
        let nothing = StatusOverride::default();
        assert!(nothing.motd.is_none() && nothing.version.is_none() && nothing.sample.is_none());
        assert!(nothing.protocol.is_none() && nothing.online.is_none());
        assert!(nothing.max_players.is_none() && nothing.favicon.is_none());
    }

    #[test]
    fn hooks_have_defaults() {
        #[derive(Default)]
        struct Nothing;
        impl Plugin for Nothing {}
        let mut plugin = Nothing;
        let registration = plugin.init("{}").unwrap();
        assert!(registration.commands.is_empty() && registration.hooks.is_empty());
        assert_eq!(plugin.work_init("{}"), Ok(()));
        assert_eq!(
            plugin.work(b"job".to_vec()),
            Err("this plugin has no background work".to_owned())
        );
        plugin.job_done(1, Ok(Vec::new()));
        plugin.job_done(2, Err("failed".into()));
    }

    #[test]
    fn text_builders_write_escaped_json() {
        let welcome = text::mini("<gold>Hi \"<player>\"</gold>")
            .arg("player", "St<b>eve\n")
            .arg("rank", "Admin");
        let value: serde_json::Value = serde_json::from_str(&welcome.to_string()).unwrap();
        assert_eq!(
            value,
            json!({
                "mini": "<gold>Hi \"<player>\"</gold>",
                "args": {"player": "St<b>eve\n", "rank": "Admin"},
            })
        );
        assert_eq!(text::mini("<red>x").to_string(), r#"{"mini":"<red>x"}"#);
        assert_eq!(text::legacy("§aHi").to_string(), r#"{"legacy":"§aHi"}"#);
        let component = text::Component::text("[a\"b]")
            .color("#ff8800")
            .bold()
            .italic()
            .underlined()
            .strikethrough()
            .obfuscated()
            .suggest_command("/msg ")
            .hover(text::Component::text("Hover").color("green"))
            .insertion("ins")
            .extra("plain")
            .extra(text::Component::text("child").open_url("https://example.org"))
            .field("font", "minecraft:uniform");
        let value: serde_json::Value = serde_json::from_str(&component.to_string()).unwrap();
        assert_eq!(
            value,
            json!({
                "text": "[a\"b]", "color": "#ff8800", "bold": true, "italic": true,
                "underlined": true, "strikethrough": true, "obfuscated": true,
                "click_event": {"action": "suggest_command", "command": "/msg "},
                "hover_event": {"action": "show_text", "value": {"text":"Hover","color":"green"}},
                "insertion": "ins",
                "extra": ["plain", {"text": "child", "click_event": {"action": "open_url", "url": "https://example.org"}}],
                "font": "minecraft:uniform",
            })
        );
        let value: serde_json::Value = text::Component::text("c")
            .copy_to_clipboard("v")
            .run_command("/x")
            .hover_text("t")
            .into();
        assert_eq!(
            value["click_event"],
            json!({"action": "run_command", "command": "/x"})
        );
        assert_eq!(
            value["hover_event"],
            json!({"action": "show_text", "value": "t"})
        );
    }

    #[test]
    fn escape_matches_the_shared_vectors() {
        for (input, escaped) in [
            ("plain", "plain"),
            ("a < b", r"a \< b"),
            ("<red>", r"\<red>"),
            (r"\", r"\\"),
            (r"\<", r"\\\<"),
            ("", ""),
        ] {
            assert_eq!(text::escape(input), escaped, "escape({input:?})");
        }
    }

    #[test]
    fn message_arguments_are_literal() {
        let invited = text::message("party.invited")
            .arg("from", "<red>Alex")
            .arg("server", "lobby");
        assert_eq!(
            serde_json::Value::from(invited),
            json!({"message":"party.invited","args":{"from":"<red>Alex","server":"lobby"}})
        );
        assert_eq!(
            Text::from(text::message("created")),
            Text::json(r#"{"message":"created"}"#)
        );
    }

    #[test]
    fn component_contents_styles_and_events() {
        fn value(component: text::Component) -> serde_json::Value {
            component.into()
        }
        assert_eq!(
            value(
                text::Component::translate("chat.type.text")
                    .with("Alex")
                    .with(text::Component::text("hi").italic())
                    .fallback("<Alex> hi")
            ),
            json!({
                "translate": "chat.type.text",
                "with": ["Alex", {"text": "hi", "italic": true}],
                "fallback": "<Alex> hi",
            })
        );
        assert_eq!(
            value(text::Component::keybind("key.jump")),
            json!({"keybind": "key.jump"})
        );
        assert_eq!(
            value(text::Component::sprite("item/diamond")),
            json!({"object": "atlas", "sprite": "item/diamond"})
        );
        assert_eq!(
            value(text::Component::sprite("block/stone").atlas("minecraft:blocks")),
            json!({"object": "atlas", "sprite": "block/stone", "atlas": "minecraft:blocks"})
        );
        assert_eq!(
            value(text::Component::head("Alex")),
            json!({"object": "player", "player": {"name": "Alex"}})
        );
        assert_eq!(
            value(text::Component::head("Alex").hat(false)),
            json!({"object": "player", "player": {"name": "Alex"}, "hat": false})
        );
        assert_eq!(
            value(
                text::Component::text("x")
                    .font("minecraft:uniform")
                    .decoration("italic", false)
                    .bold()
                    .decoration("bold", false)
                    .field("insertion", "i")
            ),
            json!({"text": "x", "font": "minecraft:uniform", "italic": false, "bold": false, "insertion": "i"})
        );
        // The host's `<shadow>` arithmetic: opacity * 255, rounded, as signed ARGB.
        for (color, opacity, argb) in [
            ("#ff0000", 0.25, json!(0x40ff0000)),
            ("#000000", 1.0, json!(-16777216)),
            ("#FFAA00", 0.5, json!(-2130728448)),
            ("#123456", 0.0, json!(0x123456)),
            ("#ffffff", 2.0, json!(-1)),
            ("#ffffff", f64::NAN, json!(0xffffff)),
            ("red", 0.5, json!("red")),
            ("#fffff", 0.5, json!("#fffff")),
            ("#+fffff", 0.5, json!("#+fffff")),
        ] {
            assert_eq!(
                value(text::Component::text("x").shadow(color, opacity))["shadow_color"],
                argb,
                "shadow({color:?}, {opacity})"
            );
        }
        assert_eq!(
            value(text::Component::text("x").change_page(3))["click_event"],
            json!({"action": "change_page", "page": 3})
        );
        assert_eq!(
            value(text::Component::text("x").hover_item("minecraft:diamond", 2))["hover_event"],
            json!({"action": "show_item", "id": "minecraft:diamond", "count": 2})
        );
        let uuid = "00000000-0000-0000-0000-000000000001";
        assert_eq!(
            value(text::Component::text("x").hover_entity("minecraft:pig", uuid))["hover_event"],
            json!({"action": "show_entity", "id": "minecraft:pig", "uuid": uuid})
        );
        assert_eq!(
            value(text::Component::text("x").hover_entity_named(
                "minecraft:pig",
                uuid,
                text::Component::text("Bob").color("red")
            ))["hover_event"],
            json!({"action": "show_entity", "id": "minecraft:pig", "uuid": uuid, "name": {"text":"Bob","color":"red"}})
        );
    }

    #[test]
    fn config_decodes_json() {
        #[derive(serde::Deserialize)]
        struct Config {
            #[serde(default)]
            deny: Option<String>,
        }
        let config: Config = config(r#"{"deny":"Mallory"}"#).unwrap();
        assert_eq!(config.deny.as_deref(), Some("Mallory"));
        let empty: Config = super::config("{}").unwrap();
        assert_eq!(empty.deny, None);
        assert!(super::config::<Config>("nope").is_err());
    }
}
