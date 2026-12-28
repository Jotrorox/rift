//! A localized greeting and a menu with a server-owned button payload.

use rift_plugin::menu::{Button, Menu, MenuEvent, MenuKind};
use rift_plugin::{
    Action, CommandSpec, Context, Hook, Plugin, Registration, SuggestKind, meta, permissions,
    players, text,
};
use serde::Deserialize;

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct Settings {
    blocked_name: Option<String>,
}

#[derive(Default)]
struct Welcome {
    settings: Settings,
    opened: u64,
}

impl Welcome {
    // Keep history queries behind the operator's execute grant.
    fn operator(&self, args: &str) -> Result<String, String> {
        if args == "version" {
            return Ok(format!("Version {}", meta::version()));
        }
        if let Some(prefix) = args.strip_prefix("search ") {
            let names: Vec<_> = players::search(prefix, 5)?
                .into_iter()
                .map(|p| p.name)
                .collect();
            return Ok(if names.is_empty() {
                "No matches".into()
            } else {
                names.join(", ")
            });
        }
        if let Some((command @ ("player" | "groups" | "preview"), target)) = args.split_once(' ') {
            let Some(p) = players::lookup(target)? else {
                return Ok("Unknown player".into());
            };
            if command == "groups" {
                return Ok(permissions::groups(&p.uuid).join(", "));
            }
            if command == "preview" {
                let language = players::get(&p.uuid)?
                    .and_then(|online| online.language)
                    .or(p.language);
                let greeting = text::message("greeting").arg("who", p.name);
                return text::to_mini(greeting, language.as_deref());
            }
            let status = if p.online { "online" } else { "offline" };
            let language = p.language.as_deref().unwrap_or("auto");
            return Ok(format!(
                "{} ({}) {status} on {}, language {language}, seen {} to {}",
                p.name, p.uuid, p.last_server, p.first_seen, p.last_seen
            ));
        }
        Ok(format!("Menus opened: {}", self.opened))
    }
}

impl Plugin for Welcome {
    fn init(&mut self, config: &str) -> Result<Registration, String> {
        self.reload(config)?;
        let command = CommandSpec::new("welcome")
            .alias("salute")
            .console()
            .suggest(SuggestKind::Fixed(vec!["menu".into(), "language".into()]));
        Ok(Registration::new()
            .command(command)
            .hooks([Hook::Login, Hook::Command]))
    }

    fn reload(&mut self, config: &str) -> Result<(), String> {
        self.settings = rift_plugin::config(config)?;
        Ok(())
    }

    fn login(&mut self, ctx: Context) -> Action {
        if self.settings.blocked_name.as_deref() == Some(&ctx.name) {
            return Action::deny("Login refused by Rust");
        }
        Action::Continue
    }

    fn command(&mut self, ctx: Context) -> Action {
        let args = ctx.args.trim();
        if ctx.console {
            return match self.operator(args) {
                Ok(text) => Action::message(text),
                Err(reason) => Action::deny(reason),
            };
        }
        if args == "language" {
            let client = players::get(&ctx.uuid)
                .ok()
                .flatten()
                .and_then(|p| p.locale);
            return Action::message(format!(
                "Client {}, language {}",
                client.as_deref().unwrap_or("unknown"),
                ctx.language.as_deref().unwrap_or("default")
            ));
        }
        if let Some(tag) = args.strip_prefix("language ") {
            let language = (tag != "auto").then_some(tag);
            return match players::set_language(&ctx.uuid, language) {
                Ok(true) => Action::message("Language updated."),
                Ok(false) => Action::message("Player history unavailable."),
                Err(reason) => Action::message(reason),
            };
        }
        if args != "menu" {
            return Action::message(text::message("greeting").arg("who", ctx.name));
        }
        let letter = Button::new("paper")
            .name(text::mini("<gold>Read your letter"))
            .id("read")
            .payload("Welcome to the lobby!")
            .close();
        let menu = Menu::hopper("mailbox")
            .title("Your mailbox")
            .slot(2, letter);
        match players::show_menu(&ctx.uuid, &menu) {
            Ok(true) => {
                self.opened += 1;
                Action::Continue
            }
            _ => Action::message("Could not open your mailbox."),
        }
    }

    fn menu(&mut self, event: MenuEvent) {
        if let MenuKind::Click { action: "read", .. } = event.kind()
            && let Ok(Some(message)) = event.payload::<String>()
        {
            let _ = players::message(&event.ctx.uuid, message);
        }
    }
}

rift_plugin::export!(Welcome);
