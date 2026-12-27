//! Exercise the client and a separate control principal on a disposable proxy.
//! Run with tests/permissions_backends.py --sdk <cargo target>/debug.
use std::{
    error::Error,
    sync::Arc,
    sync::atomic::{AtomicU64, Ordering},
    time::Duration,
};

use bytes::Bytes;
use rift_messaging::{Client as Bus, ConsumerConfig, SubscriptionScope};
use rift_permissions::{
    Change, ContextSet, Node, SubjectRef, Tristate, Uuid,
    wire::{GroupsGetRequest, PermissionDefault, RegisteredPermission},
};
use rift_permissions_client::{Client, Config, OfflinePolicy, RiftPermissions};
use tokio::time::{sleep, timeout};

const WAIT: Duration = Duration::from_secs(8);

async fn until(ready: impl Fn() -> bool) {
    timeout(Duration::from_secs(25), async {
        while !ready() {
            sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .expect("backend never reached the expected revision or connection state");
}

async fn messaging() -> Result<(), Box<dyn Error>> {
    let bus = Bus::from_environment().await?;
    let payload = Bytes::from_static(&[0, 3, 0, 255]);
    assert_eq!(
        bus.request("game.echo", payload.clone(), WAIT)
            .await?
            .payload,
        payload
    );
    let inbox = Bus::private_inbox("lobby", "test.sdk")?;
    let mut replies = bus.subscribe(&inbox, None).await?;
    bus.publish_with_reply("game.echo", Some(&inbox), payload.clone())
        .await?;
    assert_eq!(timeout(WAIT, replies.recv()).await??.payload, payload);
    let mut events = bus
        .subscribe_scoped("game.chat", Some("room"), SubscriptionScope::Local)
        .await?;
    bus.publish("game.chat", payload.clone()).await?;
    assert_eq!(timeout(WAIT, events.recv()).await??.payload, payload);

    let record = bus
        .stream_publish("jobs", "game.jobs.sdk", None, payload.clone())
        .await?;
    let consumer = ConsumerConfig {
        filter_subject: "game.jobs.sdk".into(),
        start_sequence: record.sequence,
        ..ConsumerConfig::default()
    };
    bus.consumer("jobs", "sdk", consumer).await?;
    let jobs = bus.fetch("jobs", "sdk", 4).await?;
    assert_eq!(jobs.len(), 1);
    assert_eq!(jobs[0].record.sequence, record.sequence);
    assert_eq!(jobs[0].record.message.payload, payload);
    bus.ack("jobs", "sdk", record.sequence).await?;
    assert!(bus.fetch("jobs", "sdk", 4).await?.is_empty());
    bus.delete_consumer("jobs", "sdk").await?;
    bus.close();
    Ok(())
}

async fn managed() -> Result<(), Box<dyn Error>> {
    use std::{env, io, net::TcpListener};
    let port: u16 = env::var("RIFT_SERVER_PORT")?.parse()?;
    let _socket = TcpListener::bind(("127.0.0.1", port))?;
    let config = Config::from_environment()?;
    assert_eq!(config.server, "rust");
    assert_eq!(config.group.as_deref(), Some("rust"));
    assert_eq!(config.address, env::var("RIFT_BUS_ADDRESS")?);
    assert_eq!(config.addresses.len(), 2);
    assert_eq!(config.addresses.join(","), env::var("RIFT_BUS_ADDRESSES")?);
    assert!(env::var_os("RIFT_ADMIN_TOKEN").is_none());
    let bus = Bus::from_environment().await?;
    let inbox = Bus::private_inbox(&config.server, "check")?;
    let mut replies = bus.subscribe(&inbox, None).await?;
    bus.publish(&inbox, "rust".into()).await?;
    assert_eq!(timeout(WAIT, replies.recv()).await??.payload, "rust");
    let client = Client::start(config)?;
    assert!(client.wait_online(WAIT).await);
    let entry = RegisteredPermission {
        node: "managed.rust".into(),
        description: Some("Managed probe".into()),
        default: PermissionDefault::False,
        plugin: Some("sdk".into()),
    };
    assert_eq!(client.register(&[entry]).await?, 1);
    tokio::task::spawn_blocking(|| {
        for line in io::stdin().lines() {
            if line.as_deref().is_err() || line.as_deref().is_ok_and(|s| s == "stop") {
                break;
            }
        }
    })
    .await?;
    client.shutdown()?;
    bus.close();
    Ok(())
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<(), Box<dyn Error>> {
    if std::env::args().nth(1).as_deref() == Some("--managed") {
        return managed().await;
    }
    let player = Uuid::parse(&std::env::args().nth(1).expect("player uuid"))?;
    messaging().await?;

    let mut config = Config::from_environment()?;
    config.request_timeout = Duration::from_secs(4);
    config.offline_policy = OfflinePolicy::LastSnapshot("rust-cache.json".into());
    let client = Client::start(config.clone())?;
    let mut admin = Config::from_environment()?;
    admin.token_env = "RIFT_OPERATOR_TOKEN".into();
    let operator = Client::start(admin)?;
    assert!(client.wait_online(WAIT).await && operator.wait_online(WAIT).await);
    let hello = client.hello().await?;
    assert_eq!(hello.protocol, 1);
    assert!(hello.external_contexts.iter().any(|key| key == "region"));
    let registration = RegisteredPermission {
        node: "sdk.example".into(),
        description: Some("Test an SDK permission".into()),
        default: PermissionDefault::False,
        plugin: Some("demo".into()),
    };
    let entries = (0..257)
        .map(|index| RegisteredPermission {
            node: format!("sdk.demo.{index}"),
            ..registration.clone()
        })
        .collect::<Vec<_>>();
    assert_eq!(client.register(&entries).await?, entries.len());
    assert_eq!(client.register(&[registration]).await?, 1);
    let query = GroupsGetRequest {
        names: Some(vec!["builder".into()]),
        permissions: true,
        ..GroupsGetRequest::default()
    };
    let groups = client.fetch_groups(&query).await?.groups;
    assert_eq!(groups.len(), 1);
    assert_eq!(groups[0].name, "builder");
    assert_eq!(groups[0].weight, 7);
    assert!(!groups[0].nodes.is_empty());

    let latest = Arc::new(AtomicU64::default());
    let snapshots = latest.clone();
    let _snapshot = client.on_snapshot(move |subject| {
        snapshots.store(subject.revision, Ordering::SeqCst);
    });
    let changes = Arc::new(AtomicU64::default());
    let received = changes.clone();
    let _change = client.on_change(Box::new(move |event| {
        if event.reason.as_deref() == Some("SDK integration") && event.changed.contains(&player) {
            received.store(event.revision, Ordering::SeqCst);
        }
    }));

    assert!(client.join(player).await);
    let context = ContextSet::new();
    assert_eq!(
        client.check(player, "build.place", &context),
        Tristate::True
    );
    assert_eq!(
        client.check(player, "build.delete", &context),
        Tristate::False
    );
    assert_eq!(
        client.check(player, "sdk.example", &context),
        Tristate::Undefined
    );
    assert_eq!(client.primary_group(player).as_deref(), Some("builder"));
    let grant = Change::SetNode {
        subject: SubjectRef::User(player),
        node: Node::permission("sdk.example", true)?,
    };
    assert!(client.apply(Some(player), grant.clone()).await.is_err());
    let before = client.revision();
    assert_eq!(operator.preview(None, grant.clone()).await?.ops.len(), 1);
    assert_eq!(client.hello().await?.revision, before);
    let result = operator
        .apply_with_reason(None, grant, Some("SDK integration".into()))
        .await?;
    assert_eq!(result.ops, 1);
    assert!(result.revision > before);
    assert_eq!(result.changed_users, [player]);
    until(|| {
        changes.load(Ordering::SeqCst) == result.revision
            && latest.load(Ordering::SeqCst) == result.revision
            && client.check(player, "sdk.example", &context) == Tristate::True
    })
    .await;
    assert!(operator.resync().await?.resync > hello.resync);
    let mut active = ContextSet::new();
    active.insert("region", "Spawn")?;
    active.insert("tag", "red")?;
    active.insert("tag", "event")?;
    assert!(client.report_context(player, active).await?);
    assert!(
        client
            .command(Some(player), "check Builder zone.enter")
            .await?
            .text
            .ends_with(" = true")
    );
    operator.shutdown()?;
    println!("READY");
    until(|| {
        client.revision() > result.revision
            && client.check(player, "build.place", &context) == Tristate::False
    })
    .await;
    println!("STOP");
    until(|| !client.is_online()).await;
    assert_eq!(
        client.check(player, "build.place", &context),
        Tristate::False
    );
    assert_eq!(
        client.check(player, "sdk.example", &context),
        Tristate::True
    );
    client.shutdown()?;

    let restored = Client::start(config)?;
    restored.joined(player);
    assert_eq!(
        restored.check(player, "sdk.example", &context),
        Tristate::True
    );
    assert_eq!(
        restored.check(player, "build.place", &context),
        Tristate::False
    );
    println!("OFFLINE");
    until(|| {
        restored.is_online() && restored.check(player, "build.place", &context) == Tristate::True
    })
    .await;
    assert_eq!(
        restored.check(player, "sdk.example", &context),
        Tristate::Undefined
    );
    restored.leave(player);
    assert!(restored.subject(player).is_none());
    restored.shutdown()?;
    println!("RECOVERED");
    Ok(())
}
