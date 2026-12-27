//! Run with tests/permissions_backends.py to exercise the client against Gyr.
use rift_permissions_pumpkin::{Client, Config, ContextSet};
use std::{path::Path, time::Duration};
use tokio::time::{sleep, timeout};
use uuid::Uuid;

async fn wait(condition: impl Fn() -> bool) {
    timeout(Duration::from_secs(25), async {
        while !condition() {
            sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .expect("Rift did not reach the expected state");
}

#[tokio::main(flavor = "current_thread")]
async fn main() {
    if std::env::args().nth(1).as_deref() == Some("--directory") {
        let player = Uuid::parse_str(&std::env::args().nth(2).expect("player uuid")).unwrap();
        let client = Client::start(Config::load(Path::new(".")).unwrap()).unwrap();
        wait(|| client.is_available()).await;
        assert!(client.pre_login(player).await);
        client.joined(player);
        let context = ContextSet::new();
        assert_eq!(client.check(player, "build.place", &context), Some(true));
        assert_eq!(client.check(player, "build.delete", &context), Some(false));
        assert_eq!(
            client.metadata(player, &context).unwrap().prefix.as_deref(),
            Some("[Build] ")
        );
        client.leave(player);
        client.close();
        return;
    }
    if std::env::args().nth(1).as_deref() == Some("--managed") {
        use rift_permissions::wire::{PermissionDefault, RegisteredPermission};
        use std::{env, io, net::TcpListener};
        let port: u16 = env::var("RIFT_SERVER_PORT").unwrap().parse().unwrap();
        let _socket = TcpListener::bind(("127.0.0.1", port)).unwrap();
        let config = Config::load(Path::new(".")).unwrap();
        assert_eq!(config.server, "pumpkin");
        assert_eq!(config.group.as_deref(), Some("pumpkin"));
        assert_eq!(config.address, env::var("RIFT_BUS_ADDRESS").unwrap());
        assert_eq!(config.addresses.len(), 1);
        assert_eq!(
            format!("{},{}", config.address, config.addresses[0]),
            env::var("RIFT_BUS_ADDRESSES").unwrap()
        );
        assert!(env::var_os("RIFT_ADMIN_TOKEN").is_none());
        let client = Client::start(config).unwrap();
        wait(|| client.is_available()).await;
        let entry = RegisteredPermission {
            node: "managed.pumpkin".into(),
            description: Some("Managed probe".into()),
            default: PermissionDefault::False,
            plugin: Some("sdk".into()),
        };
        assert_eq!(client.permissions().register(&[entry]).await.unwrap(), 1);
        tokio::task::spawn_blocking(|| {
            for line in io::stdin().lines() {
                if line.as_deref().is_err() || line.as_deref().is_ok_and(|s| s == "stop") {
                    break;
                }
            }
        })
        .await
        .unwrap();
        client.close();
        return;
    }
    let id = Uuid::parse_str(&std::env::args().nth(1).expect("player uuid")).unwrap();
    let client = Client::start(Config::load(Path::new(".")).unwrap()).unwrap();
    let ctx = ContextSet::new();
    assert!(client.pre_login(id).await);
    client.joined(id);
    assert_eq!(client.check(id, "build.place", &ctx), Some(true));
    assert_eq!(client.check(id, "BUILD.DELETE", &ctx), Some(false));
    assert_eq!(client.check(id, "unknown", &ctx), None);
    assert_eq!(client.check(id, "world.edit", &ctx), None);
    let mut spawn = ContextSet::new();
    spawn.insert("world", "spawn").unwrap();
    assert_eq!(client.check(id, "world.edit", &spawn), Some(true));
    assert_eq!(
        client.metadata(id, &ctx).unwrap().prefix.as_deref(),
        Some("[Build] ")
    );
    assert!(
        client
            .command(Some(id), "check Builder build.place")
            .await
            .unwrap()
            .accepted
    );
    assert!(
        !client
            .command(Some(id), "user Builder permission set owner")
            .await
            .unwrap()
            .accepted
    );
    spawn.insert("region", "Spawn").unwrap();
    spawn.insert("tag", "red").unwrap();
    spawn.insert("tag", "event").unwrap();
    spawn.insert("private", "value").unwrap();
    assert!(client.report_contexts(id, &spawn).await.unwrap());
    assert!(
        client
            .command(Some(id), "check Builder zone.enter")
            .await
            .unwrap()
            .text
            .ends_with(" = true")
    );
    let before = client.revision().unwrap();
    println!("READY");
    wait(|| {
        client.revision().is_some_and(|v| v > before)
            && client.subject(id).is_some()
            && client.check(id, "build.place", &ctx) == Some(false)
    })
    .await;
    println!("STOP");
    wait(|| !client.is_available() && client.subject(id).is_none()).await;
    assert_eq!(client.check(id, "build.other", &ctx), Some(false));
    println!("OFFLINE");
    wait(|| client.is_available() && client.check(id, "build.place", &ctx) == Some(true)).await;
    client.leave(id);
    assert!(client.subject(id).is_none());
    client.close();
    println!("RECOVERED");
}
