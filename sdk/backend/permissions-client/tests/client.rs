//! Offline behavior without a server. Live mutation, subscription and reconnect
//! coverage uses the real Gyr broker in tests/permissions_backends.py.
use std::{
    fs,
    path::PathBuf,
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};

use rift_permissions::{Change, ContextSet, Tristate, Uuid};
use rift_permissions_client::{Client, Config, Error, OfflinePolicy, RiftPermissions};
use serde_json::json;

const TOKEN: &str = "0123456789abcdef0123456789abcdef";
const ALICE: Uuid = Uuid::from_u128(1);

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let root = std::env::temp_dir().join(format!(
            "rift-sdk-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir_all(&root).unwrap();
        let cert = rcgen::generate_simple_self_signed(vec!["localhost".into()]).unwrap();
        fs::write(root.join("ca.pem"), cert.cert.pem()).unwrap();
        Self(root)
    }
    fn config(&self) -> Config {
        let mut config = Config::new(
            "127.0.0.1:9",
            "localhost",
            self.0.join("ca.pem"),
            "RIFT_TEST_UNUSED_TOKEN",
            "survival",
        );
        config.join_timeout = Duration::from_millis(20);
        config.request_timeout = Duration::from_millis(80);
        config.with_group("games")
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[tokio::test]
async fn deny_has_no_local_subject_and_never_queues_writes() {
    let dir = Fixture::new();
    let client = Client::start_with_token(dir.config(), TOKEN).unwrap();
    assert!(!client.wait_online(Duration::from_millis(10)).await);
    assert!(!client.join(ALICE).await);
    assert_eq!(
        client.check(ALICE, "fly", &ContextSet::new()),
        Tristate::Undefined
    );
    assert!(client.meta(ALICE, &ContextSet::new()).is_none());
    let change = Change::SetPrimaryGroup {
        user: ALICE,
        group: None,
    };
    assert!(matches!(
        client.apply(None, change.clone()).await,
        Err(Error::Unavailable)
    ));
    assert!(matches!(
        client.preview(None, change).await,
        Err(Error::Unavailable)
    ));
    assert!(matches!(Client::start(dir.config()), Err(Error::Config(_))));
    assert!(matches!(
        Client::start_with_token(dir.config(), "short"),
        Err(Error::Config(_))
    ));
    let mut invalid = dir.config();
    invalid.address = "host:notaport".into();
    assert!(matches!(
        Client::start_with_token(invalid, TOKEN),
        Err(Error::Config(_))
    ));
}

#[tokio::test]
async fn snapshot_survives_restart_checks_scopes_and_discards_mixed_revisions() {
    let dir = Fixture::new();
    let path = dir.0.join("replica.json");
    let mut snapshot = json!({"revision": 8, "subjects": [{
        "uuid": ALICE, "revision": 8, "primary_group": "default",
        "prefix": [], "suffix": [], "meta": [],
        "entries": [
            {"k":"perm","key":"fly","ctx":{"group":"games"},"rank":1,"v":true},
            {"k":"perm","key":"old","ctx":{},"rank":1,"v":true,"exp":1}
        ]
    }]});
    fs::write(&path, snapshot.to_string()).unwrap();
    let mut config = dir.config();
    config.offline_policy = OfflinePolicy::LastSnapshot(path.clone());
    let client = Client::start_with_token(config.clone(), TOKEN).unwrap();
    assert_eq!(client.revision(), 8);
    assert!(!client.pre_login(ALICE).await);
    client.joined(ALICE);
    assert_eq!(
        client.check(ALICE, "fly", &ContextSet::new()),
        Tristate::True
    );
    assert_eq!(
        client.check(
            ALICE,
            "fly",
            &ContextSet::of("server", "elsewhere").unwrap()
        ),
        Tristate::Undefined
    );
    assert_eq!(
        client.check(ALICE, "old", &ContextSet::new()),
        Tristate::Undefined
    );
    client.leave(ALICE);
    assert!(client.subject(ALICE).is_none());
    client.shutdown().unwrap();
    snapshot["subjects"][0]["revision"] = json!(7);
    for invalid in [snapshot.to_string(), "not json".into()] {
        fs::write(&path, invalid).unwrap();
        let client = Client::start_with_token(config.clone(), TOKEN).unwrap();
        assert_eq!(client.revision(), 0);
        assert!(!client.join(ALICE).await);
        assert!(client.subject(ALICE).is_none());
    }
}

#[tokio::test]
async fn fallback_inherits_and_emits_updates_only_while_subscribed() {
    let dir = Fixture::new();
    let path = dir.0.join("fallback.json");
    let mut config = dir.config();
    config.offline_policy = OfflinePolicy::FallbackFile(path.clone());
    assert!(matches!(
        Client::start_with_token(config.clone(), TOKEN),
        Err(Error::Config(_))
    ));
    fs::write(
        &path,
        json!({"groups":[
        {"name":"default","nodes":[{"kind":"permission","key":"chat","value":true}]},
        {"name":"vip","weight":7,"nodes":[{"kind":"meta","key":"homes","value":"5"}]}
    ],"users":[{"uuid":ALICE,"nodes":[{"kind":"inherit","group":"vip","value":true}]}]})
        .to_string(),
    )
    .unwrap();
    let client = Client::start_with_token(config.clone(), TOKEN).unwrap();
    let changes = Arc::new(AtomicUsize::new(0));
    let seen = changes.clone();
    let subscription = client.on_snapshot(move |s| {
        assert_eq!(s.revision, 0);
        seen.fetch_add(1, Ordering::SeqCst);
    });
    assert!(!client.join(ALICE).await);
    assert_eq!(
        client.check(ALICE, "chat", &ContextSet::new()),
        Tristate::True
    );
    assert_eq!(
        client.meta(ALICE, &ContextSet::new()).unwrap().meta["homes"],
        "5"
    );
    assert_eq!(client.primary_group(ALICE).as_deref(), Some("vip"));
    assert_eq!(changes.load(Ordering::SeqCst), 1);
    drop(subscription);
    client.joined(Uuid::default());
    assert_eq!(changes.load(Ordering::SeqCst), 1);
    client.shutdown().unwrap();
    fs::write(
        &path,
        json!({"users":[{"uuid":ALICE},{"uuid":ALICE}]}).to_string(),
    )
    .unwrap();
    assert!(matches!(
        Client::start_with_token(config, TOKEN),
        Err(Error::Config(_))
    ));
}
