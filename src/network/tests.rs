use super::*;
use rift::{config::Config, protocol::State};
use std::sync::Arc;

#[test]
fn group_candidates_balance_load_inherit_access_and_expand_fallbacks() {
    let mut config = Config::from_lua(
        "return {listeners={public='127.0.0.1:0'},backends={backup='127.0.0.1:25003'},
        routes={public='lobby'},service_groups={lobby={directory='servers/{name}',command={'java'},port_range={25001,25002}}},
        fallbacks={lobby={'backup'}},network={access={lobby={deny={'Blocked'}}}}}",
        "groups.lua",
    ).unwrap();
    config.add_instance("lobby", "lobby-1", 25001).unwrap();
    config.add_instance("lobby", "lobby-2", 25002).unwrap();
    let snapshot = Arc::new(Snapshot::new(config, None).unwrap());
    let metrics = Metrics::default();
    let network = Network {
        snapshot: &snapshot,
        addresses: &[],
        metrics: &metrics,
    };
    let player = snapshot
        .players
        .register([1; 16], "Alice", "lobby-1")
        .unwrap();
    assert_eq!(
        network
            .initial_candidates("lobby", false, "Bob", None)
            .unwrap(),
        ["lobby-2", "lobby-1", "backup"]
    );
    assert_eq!(
        network
            .initial_candidates("lobby-1", false, "Bob", None)
            .unwrap(),
        ["lobby-1", "backup"]
    );
    assert!(
        network
            .initial_candidates("lobby", false, "Blocked", None)
            .is_err()
    );
    assert!(
        network
            .initial_candidates("lobby-1", false, "Blocked", None)
            .is_err()
    );
    assert_eq!(network.recovery_candidates("lobby-1"), ["backup"]);
    drop(player);
    assert_eq!(
        network
            .initial_candidates("lobby", false, "Bob", None)
            .unwrap(),
        ["lobby-1", "lobby-2", "backup"]
    );
}

#[test]
fn fill_balance_prefers_the_fullest_instance_with_room() {
    let candidates = |scaling: &str, queue: Option<usize>| {
        let mut config = Config::from_lua(
            &format!(
                "return {{listeners={{public='127.0.0.1:0'}},backends={{}},routes={{public='lobby'}},
                service_groups={{lobby={{directory='servers/{{name}}',command={{'java'}},port_range={{25001,25003}},balance='fill'{scaling}}}}}}}"
            ),
            "fill.lua",
        )
        .unwrap();
        for (name, port) in [("lobby-1", 25001), ("lobby-2", 25002), ("lobby-3", 25003)] {
            config.add_instance("lobby", name, port).unwrap();
        }
        let mut snapshot = Snapshot::new(config, None).unwrap();
        // Extensions need online mode; only the queue capacity matters here.
        if let Some(capacity) = queue {
            let extensions = Config::from_lua(
                &format!(
                    "return {{listeners={{public='127.0.0.1:0'}},backends={{lobby='127.0.0.1:1'}},routes={{public='lobby'}},
                    authentication={{online_mode=true}},forwarding={{mode='velocity',secret_env='TEST_SECRET'}},
                    extensions={{api_version=1,queues={{lobby={capacity}}}}}}}"
                ),
                "fill-queues.lua",
            )
            .unwrap();
            snapshot.config.extensions = extensions.extensions;
        }
        let _players = [
            snapshot.players.register([1; 16], "Alice", "lobby-2"),
            snapshot.players.register([2; 16], "Bob", "lobby-2"),
            snapshot.players.register([3; 16], "Carol", "lobby-3"),
        ];
        snapshot.candidates(&["lobby".into()])
    };
    let scaling =
        |capacity| format!(",scaling={{capacity_per_instance={capacity},min_instances=0}}");
    assert_eq!(candidates("", None), ["lobby-2", "lobby-3", "lobby-1"]);
    // The room limit is scaling's capacity, else the group's queue capacity.
    assert_eq!(
        candidates(&scaling(2), None),
        ["lobby-3", "lobby-1", "lobby-2"]
    );
    assert_eq!(candidates("", Some(1)), ["lobby-1", "lobby-3", "lobby-2"]);
    assert_eq!(
        candidates(&scaling(3), Some(1)),
        ["lobby-2", "lobby-3", "lobby-1"]
    );
}

#[tokio::test]
async fn stale_backend_candidates_fail_before_health_lookup_or_process_admission() {
    let snapshot = Arc::new(Snapshot::new(config(), None).unwrap());
    let metrics = Metrics::default();
    let network = Network {
        snapshot: &snapshot,
        addresses: &[],
        metrics: &metrics,
    };
    assert_eq!(
        network.prepare_backend("removed").await.unwrap_err().kind(),
        io::ErrorKind::NotFound
    );
}

fn config() -> Config {
    Config::from_lua(
        "return {
            listeners = { public = '127.0.0.1:0' },
            backends = {
                lobby = '127.0.0.1:25001',
                backup = '127.0.0.1:25002',
                survival = '127.0.0.1:25003',
                restricted = '127.0.0.1:25004',
            },
            routes = { public = 'survival' },
            fallbacks = {
                survival = { 'restricted', 'backup', 'lobby' },
                restricted = { 'lobby' },
                backup = { 'survival' },
            },
            network = {
                initial = { 'restricted', 'lobby', 'backup' },
                hubs = { 'lobby', 'backup' },
                access = {
                    restricted = { allow = { 'Alice' }, deny = { 'Bob' } },
                },
            },
        }",
        "network-policy.lua",
    )
    .unwrap()
}

#[test]
fn explicit_initial_order_filters_access_without_using_backend_fallbacks() {
    let snapshot = Arc::new(Snapshot::new(config(), None).unwrap());
    let metrics = Metrics::default();
    let network = Network {
        snapshot: &snapshot,
        addresses: &[],
        metrics: &metrics,
    };
    assert_eq!(
        network
            .initial_candidates("survival", true, "ALICE", None)
            .unwrap(),
        ["restricted", "lobby", "backup"]
    );
    assert_eq!(
        network
            .initial_candidates("survival", true, "Bob", None)
            .unwrap(),
        ["lobby", "backup"]
    );
    // An explicit initial list replaces the direct primary, including its ACL.
    assert_eq!(
        network
            .initial_candidates("restricted", true, "Eve", None)
            .unwrap(),
        ["lobby", "backup"]
    );
}

#[test]
fn selected_route_permissions_are_terminal_and_cannot_be_bypassed_by_fallbacks() {
    let snapshot = Arc::new(Snapshot::new(config(), None).unwrap());
    let metrics = Metrics::default();
    let network = Network {
        snapshot: &snapshot,
        addresses: &[],
        metrics: &metrics,
    };
    let error = network
        .initial_candidates("restricted", false, "Bob", None)
        .unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::PermissionDenied);
    assert_eq!(
        network
            .initial_candidates("restricted", false, "Alice", None)
            .unwrap(),
        ["restricted", "lobby"]
    );
    assert_eq!(
        network
            .initial_candidates("missing", false, "Alice", None)
            .unwrap_err()
            .kind(),
        io::ErrorKind::PermissionDenied
    );
}

#[test]
fn ordinary_routes_keep_their_order_and_filter_restricted_fallbacks() {
    let snapshot = Arc::new(Snapshot::new(config(), None).unwrap());
    let metrics = Metrics::default();
    let network = Network {
        snapshot: &snapshot,
        addresses: &[],
        metrics: &metrics,
    };
    assert_eq!(
        network
            .initial_candidates("survival", false, "Eve", None)
            .unwrap(),
        ["survival", "backup", "lobby"]
    );
    assert_eq!(
        network
            .initial_candidates("survival", false, "Alice", None)
            .unwrap(),
        ["survival", "restricted", "backup", "lobby"]
    );
}

#[test]
fn recovery_prefers_hubs_then_flat_fallbacks_excluding_the_current_server() {
    let mut config = config();
    config.network.hubs = vec!["lobby".into(), "survival".into(), "backup".into()];
    let snapshot = Arc::new(Snapshot::new(config, None).unwrap());
    let metrics = Metrics::default();
    let network = Network {
        snapshot: &snapshot,
        addresses: &[],
        metrics: &metrics,
    };
    assert_eq!(
        network.recovery_candidates("survival"),
        ["lobby", "backup", "restricted"]
    );
    assert_eq!(network.recovery_candidates("lobby"), ["survival", "backup"]);
    assert_eq!(network.recovery_candidates("backup"), ["lobby", "survival"]);
}

#[test]
fn no_configured_recovery_destinations_means_no_implicit_cross_server_access() {
    let mut config = config();
    config.network.hubs.clear();
    config.fallbacks.clear();
    let snapshot = Arc::new(Snapshot::new(config, None).unwrap());
    let metrics = Metrics::default();
    let network = Network {
        snapshot: &snapshot,
        addresses: &[],
        metrics: &metrics,
    };
    assert!(network.recovery_candidates("survival").is_empty());
}

#[test]
fn reloads_share_registry_and_old_session_cleanup_releases_new_snapshot_reservations() {
    let original = Snapshot::new(config(), None).unwrap();
    let guard = original
        .players
        .register([1; 16], "Alice", "lobby")
        .unwrap();
    let mut changed = config();
    changed.network.access.get_mut("restricted").unwrap().allow = Some(Vec::new());
    let updated = Snapshot::new(changed, Some(&original)).unwrap();
    assert!(Arc::ptr_eq(&original.players, &updated.players));
    assert_eq!(updated.players.get(&[1; 16]).unwrap().server, "lobby");
    assert_eq!(
        updated
            .players
            .register([2; 16], "aLiCe", "backup")
            .unwrap_err()
            .kind(),
        io::ErrorKind::AlreadyExists
    );
    guard.set_server("survival");
    assert_eq!(updated.players.get(&[1; 16]).unwrap().server, "survival");
    drop(original);
    drop(guard);
    assert!(updated.players.is_empty());
    let _new_guard = updated
        .players
        .register([2; 16], "Alice", "backup")
        .unwrap();
    assert_eq!(updated.players.len(), 1);
}

async fn managed_packet(
    stream: &mut (impl tokio::io::AsyncRead + Unpin),
) -> rift::protocol::Packet {
    rift::protocol::Reader::default()
        .read(stream, rift::protocol::Codec::default())
        .await
        .unwrap()
        .unwrap()
}

async fn managed_joined_session() -> (
    Session<tokio::io::DuplexStream, TcpStream>,
    tokio::io::DuplexStream,
    TcpStream,
) {
    use rift::protocol::{Codec, Handshake, NextState, Packet, write_string};
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let upstream = TcpStream::connect(listener.local_addr().unwrap())
        .await
        .unwrap();
    let (mut backend, _) = listener.accept().await.unwrap();
    let (mut client, input) = tokio::io::duplex(65536);
    let handshake = Handshake {
        protocol: 774,
        address: "play.test".into(),
        port: 25565,
        next_state: NextState::Login,
    };
    Codec::default()
        .write(&mut client, &handshake.packet())
        .await
        .unwrap();
    let mut session = Session::accept(input).await.unwrap();
    session.enable_network().unwrap();
    let mut login = Vec::new();
    write_string("Player", &mut login);
    login.extend([7; 16]);
    Codec::default()
        .write(&mut client, &Packet::new(0, login))
        .await
        .unwrap();
    session.read_login_start().await.unwrap();
    session.connect_backend(upstream).await.unwrap();
    managed_packet(&mut backend).await;
    managed_packet(&mut backend).await;
    let mut success = vec![7; 16];
    write_string("Player", &mut success);
    success.push(0);
    Codec::default()
        .write(&mut backend, &Packet::new(2, success))
        .await
        .unwrap();
    session.forward().await.unwrap();
    managed_packet(&mut client).await;
    Codec::default()
        .write(&mut client, &Packet::empty(3))
        .await
        .unwrap();
    session.forward().await.unwrap();
    managed_packet(&mut backend).await;
    Codec::default()
        .write(&mut backend, &Packet::empty(3))
        .await
        .unwrap();
    session.forward().await.unwrap();
    managed_packet(&mut client).await;
    Codec::default()
        .write(&mut client, &Packet::empty(3))
        .await
        .unwrap();
    session.forward().await.unwrap();
    managed_packet(&mut backend).await;
    let mut join = vec![0, 0, 0, 1, 0, 1];
    write_string("minecraft:overworld", &mut join);
    join.extend([20, 8, 8, 0, 1, 0, 0]);
    write_string("minecraft:overworld", &mut join);
    join.extend([0; 8]);
    join.extend([0, 255, 0, 0, 0, 0, 63, 0]);
    Codec::default()
        .write(&mut backend, &Packet::new(0x30, join))
        .await
        .unwrap();
    session.forward().await.unwrap();
    managed_packet(&mut client).await;
    assert!(session.can_switch());
    (session, client, backend)
}

#[tokio::test]
async fn managed_startup_keeps_current_world_live_until_destination_ready() {
    use rift::protocol::{Codec, Packet, write_string};
    timeout(Duration::from_secs(3), async {
        let snapshot = Arc::new(Snapshot::new(config(), None).unwrap());
        let metrics = Metrics::default();
        let network = Network {
            snapshot: &snapshot,
            addresses: &[],
            metrics: &metrics,
        };
        let (mut session, mut client, mut backend) = managed_joined_session().await;
        let mut event = Connection::new("public", "127.0.0.1:1234".parse().unwrap());
        let (ready, readiness) = tokio::sync::oneshot::channel::<()>();
        let startup = async {
            readiness.await.unwrap();
            Ok(None)
        };
        let peer = async {
            // Readiness is withheld until both directions and a repeated player
            // command have been serviced: a blocking startup would deadlock.
            let keepalive = Packet::new(0x2b, 123_i64.to_be_bytes().to_vec());
            Codec::default()
                .write(&mut backend, &keepalive)
                .await
                .unwrap();
            assert_eq!(managed_packet(&mut client).await, keepalive);
            let reply = Packet::new(0x1b, 123_i64.to_be_bytes().to_vec());
            Codec::default().write(&mut client, &reply).await.unwrap();
            assert_eq!(managed_packet(&mut backend).await, reply);
            let mut command = Vec::new();
            write_string("server backup", &mut command);
            Codec::default()
                .write(&mut client, &Packet::new(6, command))
                .await
                .unwrap();
            let notice = managed_packet(&mut client).await;
            assert_eq!(notice.id, 0x77);
            assert!(
                notice
                    .data
                    .windows(b"server is starting".len())
                    .any(|part| part == b"server is starting")
            );
            ready.send(()).unwrap();
        };
        let (result, ()) = tokio::join!(
            network.forward_during_startup(&mut session, "lobby", &mut event, startup),
            peer
        );
        assert!(result.unwrap().is_none());
        assert!(session.can_switch());
        assert!(session.backend().is_some());
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn managed_startup_aborts_on_disconnect_and_drops_pending_reservation_future() {
    use rift::protocol::{Codec, ProtocolVersion};
    use std::sync::atomic::{AtomicBool, Ordering};
    use tokio::io::AsyncWriteExt;
    struct Released(Arc<AtomicBool>);
    impl Drop for Released {
        fn drop(&mut self) {
            self.0.store(true, Ordering::SeqCst);
        }
    }
    timeout(Duration::from_secs(3), async {
        for reason in ["client", "backend", "kick"] {
            let snapshot = Arc::new(Snapshot::new(config(), None).unwrap());
            let metrics = Metrics::default();
            let network = Network {
                snapshot: &snapshot,
                addresses: &[],
                metrics: &metrics,
            };
            let (mut session, mut client, mut backend) = managed_joined_session().await;
            let mut event = Connection::new("public", "127.0.0.1:1234".parse().unwrap());
            let released = Arc::new(AtomicBool::new(false));
            let reservation = Released(released.clone());
            let startup = async move {
                let _reservation = reservation;
                std::future::pending().await
            };
            let peer = async {
                match reason {
                    "client" => client.shutdown().await.unwrap(),
                    "backend" => backend.shutdown().await.unwrap(),
                    _ => {
                        let kick = rift::protocol::disconnect(
                            Some(ProtocolVersion::new(774).unwrap()),
                            State::Play,
                            "Banned by the current backend",
                        )
                        .unwrap();
                        Codec::default().write(&mut backend, &kick).await.unwrap();
                        assert_eq!(managed_packet(&mut client).await, kick);
                    }
                }
            };
            let (result, ()) = tokio::join!(
                network.forward_during_startup(&mut session, "lobby", &mut event, startup),
                peer
            );
            let expected = match reason {
                "client" => io::ErrorKind::UnexpectedEof,
                "backend" => io::ErrorKind::ConnectionAborted,
                _ => io::ErrorKind::PermissionDenied,
            };
            assert_eq!(result.unwrap_err().kind(), expected, "{reason}");
            assert!(released.load(Ordering::SeqCst), "{reason}");
            if reason != "backend" {
                assert!(!session.can_switch(), "{reason}");
            }
        }
    })
    .await
    .unwrap();
}

// These peers exercise the real TCP attachment/command path. Authentication
// itself is covered by auth/session tests; this fixture supplies its verified
// profile directly without contacting Mojang or needing account credentials.
#[tokio::test]
async fn queue_command_waits_for_capacity_and_transfer_policy_runs_before_target_tcp() {
    use rift::{
        auth::AuthenticatedProfile,
        extensions::{Context, Extensions},
        protocol::{Codec, Handshake, NextState, Packet, ProtocolVersion, Reader, write_string},
        session::SessionEvent,
    };
    use tokio::{
        io::{AsyncRead, DuplexStream},
        net::TcpListener,
        time::{Duration, timeout},
    };
    async fn read(stream: &mut (impl AsyncRead + Unpin)) -> Packet {
        Reader::default()
            .read(stream, Codec::default())
            .await
            .unwrap()
            .unwrap()
    }
    timeout(Duration::from_secs(5), async {
        let lobby = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let game = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let mut cfg = config();
        cfg.backends.insert("lobby".into(), rift::routing::Backend::parse(&lobby.local_addr().unwrap().to_string()).unwrap());
        cfg.backends.insert("survival".into(), rift::routing::Backend::parse(&game.local_addr().unwrap().to_string()).unwrap());
        // A 1.12.2 backend that takes only its own version and older ones.
        cfg.backends.insert("classic".into(), rift::routing::Backend::parse("127.0.0.1:1").unwrap()
            .with_version(ProtocolVersion::from_release("1.12.2").unwrap())
            .with_clients(rift::protocol::ClientVersions::parse(["older"]).unwrap()));
        let snapshot = Arc::new(Snapshot::new(cfg.clone(), None).unwrap());
        let extension_config = Config::from_lua(r#"return {
            listeners={public='127.0.0.1:0'}, backends={lobby='127.0.0.1:1',survival='127.0.0.1:2'}, routes={public='lobby'},
            authentication={online_mode=true},forwarding={mode='velocity',secret_env='TEST_SECRET'},
            extensions={api_version=1, queues={survival=1},
                commands={queue={permission='queue.use',run=function() return {queue='survival'} end}},
                before_transfer=function(ctx)
                    if ctx.reason ~= 'queue' then return {deny={text='Use the queue',color='gold'}} end
                end,
                after_transfer=function(ctx) rift.publish('observed', tostring(ctx.success)) end
            }
        }"#, "network-extensions.lua").unwrap();
        let extensions = Extensions::new(&extension_config, snapshot.messaging.clone(), None).unwrap();
        let grant = rift_permissions::Change::SetNode {
            subject: rift_permissions::SubjectRef::Group("default".into()),
            node: rift_permissions::Node::permission("queue.use", true).unwrap(),
        };
        extensions.permissions().apply(rift_permissions::Actor::Cli, grant).unwrap();
        let mut observations = snapshot.messaging.subscribe("observed", None).unwrap();
        let profile = AuthenticatedProfile { uuid: [7;16], name: "Player".into(), properties: vec![] };
        let mut occupant = extensions.session(Context::authenticated(2, &profile)).unwrap();
        occupant.reserve("survival").unwrap(); occupant.ready("survival").await;
        let metrics = Metrics::default();
        let network = Network { snapshot: &snapshot, addresses: &[], metrics: &metrics };
        let (mut client, input) = tokio::io::duplex(65536);
        let handshake = Handshake { protocol:774, address:"play.test".into(),port:25565,next_state:NextState::Login };
        Codec::default().write(&mut client, &handshake.packet()).await.unwrap();
        let mut session: Session<DuplexStream, TcpStream> = Session::accept(input).await.unwrap();
        session.enable_network().unwrap();
        session.set_extension(extensions.session(Context::authenticated(1, &profile)).unwrap());
        let mut login = Vec::new(); write_string("Player", &mut login); login.extend([7;16]);
        Codec::default().write(&mut client, &Packet::new(0, login)).await.unwrap();
        session.read_login_start().await.unwrap();
        let mut event = Connection::new("public", "127.0.0.1:1234".parse().unwrap());
        network.connect_initial(&mut session, &["lobby".into()], &mut (Instant::now()+Duration::from_secs(1)), &mut event).await.unwrap();
        let (mut backend, _) = lobby.accept().await.unwrap();
        read(&mut backend).await; read(&mut backend).await;
        let mut success = vec![7;16]; write_string("Player", &mut success); success.push(0);
        Codec::default().write(&mut backend, &Packet::new(2, success)).await.unwrap();
        session.forward().await.unwrap(); read(&mut client).await;
        Codec::default().write(&mut client, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap(); read(&mut backend).await;
        Codec::default().write(&mut backend, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap(); read(&mut client).await;
        Codec::default().write(&mut client, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap(); read(&mut backend).await;
        let mut join = vec![0,0,0,1,0,1]; write_string("minecraft:overworld", &mut join);
        join.extend([20,8,8,0,1,0,0]); write_string("minecraft:overworld", &mut join);
        join.extend([0;8]); join.extend([0,255,0,0,0,0,63,0]);
        Codec::default().write(&mut backend, &Packet::new(0x30,join)).await.unwrap();
        session.forward().await.unwrap(); read(&mut client).await;
        session.extension.as_mut().unwrap().ready("lobby").await;
        assert!(session.can_switch());

        // A target whose translation setting leaves this 1.21.11 player out
        // says so instead of reporting an outage.
        assert!(network.command(&mut session,"lobby","server classic",&mut event).await.unwrap().is_none());
        let refused = read(&mut client).await;
        let reason = b"This server does not accept your Minecraft version.";
        assert!(refused.data.windows(reason.len()).any(|window| window == reason), "{refused:?}");

        // A manually typed built-in route cannot bypass the extension policy,
        // and the player sees the hook's reason with its formatting.
        assert!(network.command(&mut session,"lobby","server survival",&mut event).await.unwrap().is_none());
        let denied = read(&mut client).await;
        assert_eq!(denied.id, 0x77);
        let contains = |needle: &[u8]| denied.data.windows(needle.len()).any(|window| window == needle);
        assert!(contains(b"Unable to switch servers: ") && contains(b"Use the queue"));
        assert!(contains(b"color") && contains(b"gold"));
        assert!(timeout(Duration::from_millis(10), game.accept()).await.is_err());
        let mut command=Vec::new(); write_string("queue", &mut command);
        Codec::default().write(&mut client, &Packet::new(6,command)).await.unwrap();
        let SessionEvent::ProxyCommand(command) = session.forward().await.unwrap() else { panic!("queue was forwarded") };
        assert!(network.command(&mut session,"lobby",&command,&mut event).await.unwrap().is_none());
        assert_eq!(read(&mut client).await.id, 0x77);
        assert!(session.extension.as_ref().unwrap().queued_target().unwrap().is_none());
        drop(occupant);
        let target=session.extension.as_ref().unwrap().queued_target().unwrap().unwrap();
        assert_eq!(target,"survival");
        let replacement=async {
            let (mut target, _) = game.accept().await.unwrap();
            read(&mut target).await; read(&mut target).await;
            let rejection=rift::protocol::disconnect(Some(ProtocolVersion::new(774).unwrap()),State::Login,"Target whitelist").unwrap();
            Codec::default().write(&mut target,&rejection).await.unwrap();
        };
        let targets = [target];
        let (result, ())=tokio::join!(network.switch_for(&mut session,"lobby",&targets,&mut event,"queue"),replacement);
        assert_eq!(result.unwrap_err().kind(),io::ErrorKind::PermissionDenied);
        assert!(session.can_switch());
        assert_eq!(observations.recv().await.unwrap().payload.as_ref(),b"false");
        // The queued preflight failure released the target slot; the original
        // attachment can still relay packets, with no second client connection.
        session.extension.as_ref().unwrap().leave_queue();
        let next=extensions.session(Context::authenticated(3,&profile)).unwrap();
        next.reserve("survival").unwrap();
        Codec::default().write(&mut backend,&Packet::new(0x42,vec![1,2,3])).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(read(&mut client).await,Packet::new(0x42,vec![1,2,3]));
    }).await.unwrap();
}

#[tokio::test]
async fn initial_selection_skips_backends_that_cannot_serve_the_client_version() {
    // 1.11.2 is older than anything Rift translates.
    selection_skips(|backend| {
        backend.with_version(rift::protocol::ProtocolVersion::from_release("1.11.2").unwrap())
    })
    .await;
}

#[tokio::test]
async fn initial_selection_skips_backends_whose_translation_setting_leaves_the_client_out() {
    // The 1.21.8 player is newer than this 1.21.6 backend, which takes only
    // its own version and older ones.
    selection_skips(|backend| {
        backend
            .with_version(rift::protocol::ProtocolVersion::from_release("1.21.6").unwrap())
            .with_clients(rift::protocol::ClientVersions::parse(["older"]).unwrap())
    })
    .await;
}

/// A 1.21.8 player with the candidates `ancient`, which `unservable` makes a
/// backend that cannot take them, and `legacy` on 1.21.6: the player lands on
/// `legacy`, and `ancient` alone refuses them without being contacted.
async fn selection_skips(unservable: impl Fn(rift::routing::Backend) -> rift::routing::Backend) {
    use rift::protocol::{
        Codec, Handshake, NextState, Packet, ProtocolVersion, Reader, write_string,
    };
    use tokio::{
        io::DuplexStream,
        net::TcpListener,
        time::{Duration, timeout},
    };
    timeout(Duration::from_secs(5), async {
        let ancient = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let legacy = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let backend = |listener: &TcpListener| {
            rift::routing::Backend::parse(&listener.local_addr().unwrap().to_string()).unwrap()
        };
        let mut cfg = config();
        cfg.backends
            .insert("ancient".into(), unservable(backend(&ancient)));
        cfg.backends.insert(
            "legacy".into(),
            backend(&legacy).with_version(ProtocolVersion::from_release("1.21.6").unwrap()),
        );
        let snapshot = Arc::new(Snapshot::new(cfg, None).unwrap());
        let metrics = Metrics::default();
        let network = Network {
            snapshot: &snapshot,
            addresses: &[],
            metrics: &metrics,
        };
        let client_session = || async {
            let (mut client, input) = tokio::io::duplex(65536);
            let handshake = Handshake {
                protocol: 772,
                address: "play.test".into(),
                port: 25565,
                next_state: NextState::Login,
            };
            Codec::default()
                .write(&mut client, &handshake.packet())
                .await
                .unwrap();
            let mut session: Session<DuplexStream, TcpStream> =
                Session::accept(input).await.unwrap();
            let mut login = Vec::new();
            write_string("Player", &mut login);
            login.extend([7; 16]);
            Codec::default()
                .write(&mut client, &Packet::new(0, login))
                .await
                .unwrap();
            session.read_login_start().await.unwrap();
            (session, client)
        };
        let mut event = Connection::new("public", "127.0.0.1:1234".parse().unwrap());
        let (mut session, _client) = client_session().await;
        let selected = network
            .connect_initial(
                &mut session,
                &["ancient".into(), "legacy".into()],
                &mut (Instant::now() + Duration::from_secs(1)),
                &mut event,
            )
            .await
            .unwrap();
        assert_eq!(selected, "legacy");
        let (mut stream, _) = legacy.accept().await.unwrap();
        let handshake = Reader::default()
            .read(&mut stream, Codec::default())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(Handshake::decode(&handshake).unwrap().protocol, 771);
        assert!(
            timeout(Duration::from_millis(20), ancient.accept())
                .await
                .is_err()
        );

        let (mut session, _client) = client_session().await;
        let error = network
            .connect_initial(
                &mut session,
                &["ancient".into()],
                &mut (Instant::now() + Duration::from_secs(1)),
                &mut event,
            )
            .await
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::Unsupported);
        assert!(
            timeout(Duration::from_millis(20), ancient.accept())
                .await
                .is_err()
        );
    })
    .await
    .unwrap();
}

#[test]
fn access_rules_admit_permission_groups_and_nodes_and_gate_the_server_command() {
    use rift_permissions::{Actor, Change, Node, SubjectRef, Uuid};
    let source = "return {
        listeners={public='127.0.0.1:0'},
        backends={lobby='127.0.0.1:25566', vip='127.0.0.1:25567', staff='127.0.0.1:25568'},
        routes={public='lobby'},
        network={
            server_permission='Rift.Command.Server',
            access={
                vip={groups={'VIP','staff'}, deny={'Banned'}},
                staff={permission='rift.server.staff', allow={'Owner'}},
            },
        },
    }";
    let config = Config::from_lua(source, "access.lua").unwrap();
    assert_eq!(
        config.network.server_permission.as_deref(),
        Some("rift.command.server")
    );
    assert_eq!(config.network.access["vip"].groups, ["vip", "staff"]);
    let snapshot = Snapshot::new(config, None).unwrap();
    let authority = snapshot.extensions.permissions();
    let apply = |change| authority.apply(Actor::Cli, change).unwrap();
    let member = Uuid::from_bytes([1; 16]);
    let holder = Uuid::from_bytes([2; 16]);
    let nobody = Uuid::from_bytes([3; 16]);

    // Unrestricted backends stay public; restricted ones admit only listed
    // names until the store says otherwise. Nobody may use `/server` yet.
    for uuid in [None, Some(member), Some(holder), Some(nobody)] {
        assert!(snapshot.admits("lobby", "Player", uuid));
        assert!(!snapshot.admits("vip", "Player", uuid));
        assert!(!snapshot.admits("staff", "Player", uuid));
        assert!(!snapshot.may_use_server_command(uuid));
    }
    assert!(snapshot.admits("staff", "owner", None));

    apply(Change::CreateGroup {
        name: "staff".into(),
        weight: 10,
        display_name: None,
    });
    apply(Change::SetNode {
        subject: SubjectRef::User(member),
        node: Node::inherit("staff", true).unwrap(),
    });
    apply(Change::SetNode {
        subject: SubjectRef::Group("staff".into()),
        node: Node::permission("rift.command.server", true).unwrap(),
    });
    apply(Change::SetNode {
        subject: SubjectRef::User(holder),
        node: Node::permission("rift.server.*", true).unwrap(),
    });
    assert!(snapshot.admits("vip", "Member", Some(member)));
    assert!(
        !snapshot.admits("vip", "Banned", Some(member)),
        "a deny entry wins over a group"
    );
    assert!(!snapshot.admits("staff", "Member", Some(member)));
    assert!(
        snapshot.admits("staff", "Holder", Some(holder)),
        "wildcards grant the node"
    );
    assert!(!snapshot.admits("vip", "Holder", Some(holder)));
    assert!(!snapshot.admits("vip", "Nobody", Some(nobody)));
    assert!(snapshot.may_use_server_command(Some(member)));
    assert!(!snapshot.may_use_server_command(Some(holder)));

    // `default` membership is implicit, so a rule naming it admits everyone
    // the store knows, but not a player without a UUID.
    let mut config = snapshot.config.clone();
    config.network.access.get_mut("vip").unwrap().groups = vec!["default".into()];
    config.network.server_permission = None;
    let snapshot = Snapshot::new(config, Some(&snapshot)).unwrap();
    assert!(snapshot.admits("vip", "Nobody", Some(nobody)));
    assert!(!snapshot.admits("vip", "Nobody", None));
    assert!(snapshot.may_use_server_command(None));
}

#[test]
fn access_rule_groups_and_permissions_are_validated() {
    let source = |rule: &str| {
        format!(
            "return {{ listeners={{public='127.0.0.1:0'}}, backends={{lobby='127.0.0.1:25566'}}, routes={{public='lobby'}}, network={rule} }}"
        )
    };
    for (rule, error) in [
        (
            "{access={lobby={groups={'bad name'}}}}",
            "network.access.lobby.groups",
        ),
        ("{access={lobby={groups={'vip','VIP'}}}}", "duplicate group"),
        (
            "{access={lobby={permission='rift.server.*'}}}",
            "network.access.lobby.permission",
        ),
        (
            "{access={lobby={permission='a..b'}}}",
            "network.access.lobby.permission",
        ),
        (
            "{access={lobby={permission=true}}}",
            "network.access.lobby.permission",
        ),
        ("{server_permission='*'}", "network.server_permission"),
        ("{access={lobby={group={'vip'}}}}", "group"),
    ] {
        let message = Config::from_lua(&source(rule), "access.lua")
            .unwrap_err()
            .to_string();
        assert!(message.contains(error), "{rule}: {message}");
    }
}

/// With signed chat, a denied signed message costs the player their chat
/// signing: Rift logs them in to the same server again. That is no transfer,
/// so neither the transfer policy nor the server's queue is consulted.
#[tokio::test]
async fn a_denied_signed_chat_message_logs_the_player_in_to_their_server_again() {
    use rift::{
        auth::AuthenticatedProfile,
        extensions::{Context, Extensions},
        protocol::{Codec, Handshake, NextState, Packet, Reader, write_string, write_varint},
        session::SessionEvent,
    };
    use tokio::{
        io::{AsyncRead, DuplexStream},
        net::TcpListener,
        time::{Duration, timeout},
    };
    async fn read(stream: &mut (impl AsyncRead + Unpin)) -> Packet {
        Reader::default()
            .read(stream, Codec::default())
            .await
            .unwrap()
            .unwrap()
    }
    // A 1.21.11 Chat Message with a signature and a last-seen update.
    fn signed_chat(text: &str) -> Packet {
        let mut data = Vec::new();
        write_string(text, &mut data);
        data.extend(1_800_000_000_000_i64.to_be_bytes());
        data.extend(1_i64.to_be_bytes());
        data.push(1);
        data.extend([1; 256]);
        write_varint(0, &mut data);
        data.extend([0, 0, 0, 0]);
        Packet::new(0x08, data)
    }
    timeout(Duration::from_secs(5), async {
        let lobby = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let mut cfg = config();
        cfg.backends.insert(
            "lobby".into(),
            // Declared, so that no status ping asks the backend for it.
            rift::routing::Backend::parse(&lobby.local_addr().unwrap().to_string())
                .unwrap()
                .with_version(rift::protocol::ProtocolVersion::new(774).unwrap()),
        );
        let snapshot = Arc::new(Snapshot::new(cfg.clone(), None).unwrap());
        let extension_config = Config::from_lua(
            r#"return {
            listeners={public='127.0.0.1:0'}, backends={lobby='127.0.0.1:1'}, routes={public='lobby'},
            authentication={online_mode=true},forwarding={mode='velocity',secret_env='TEST_SECRET'},
            extensions={api_version=2, queues={lobby=1},
                chat=function(ctx) if ctx.text == 'muted' then return {deny='You are muted.'} end end,
                before_transfer=function() return {deny='No transfers'} end
            }
        }"#,
            "network-chat.lua",
        )
        .unwrap();
        let extensions =
            Extensions::new(&extension_config, snapshot.messaging.clone(), None).unwrap();
        let profile = AuthenticatedProfile {
            uuid: [7; 16],
            name: "Player".into(),
            properties: vec![],
        };
        let metrics = Metrics::default();
        let network = Network {
            snapshot: &snapshot,
            addresses: &[],
            metrics: &metrics,
        };
        let (mut client, input) = tokio::io::duplex(65536);
        let handshake = Handshake {
            protocol: 774,
            address: "play.test".into(),
            port: 25565,
            next_state: NextState::Login,
        };
        let codec = Codec::default();
        codec.write(&mut client, &handshake.packet()).await.unwrap();
        let mut session: Session<DuplexStream, TcpStream> = Session::accept(input).await.unwrap();
        session.enable_network().unwrap();
        session.set_extension(
            extensions
                .session(Context::authenticated(1, &profile))
                .unwrap(),
        );
        let mut login = Vec::new();
        write_string("Player", &mut login);
        login.extend([7; 16]);
        codec.write(&mut client, &Packet::new(0, login)).await.unwrap();
        session.read_login_start().await.unwrap();
        let mut event = Connection::new("public", "127.0.0.1:1234".parse().unwrap());
        network
            .connect_initial(
                &mut session,
                &["lobby".into()],
                &mut (Instant::now() + Duration::from_secs(1)),
                &mut event,
            )
            .await
            .unwrap();
        let mut success = vec![7; 16];
        write_string("Player", &mut success);
        success.push(0);
        let success = Packet::new(2, success);
        let mut join = vec![0, 0, 0, 1, 0, 1];
        write_string("minecraft:overworld", &mut join);
        join.extend([20, 8, 8, 0, 1, 0, 0]);
        write_string("minecraft:overworld", &mut join);
        join.extend([0; 8]);
        join.extend([0, 255, 0, 0, 0, 0, 63, 0]);
        let join = Packet::new(0x30, join);
        let (mut backend, _) = lobby.accept().await.unwrap();
        read(&mut backend).await;
        read(&mut backend).await;
        codec.write(&mut backend, &success).await.unwrap();
        session.forward().await.unwrap();
        read(&mut client).await;
        codec.write(&mut client, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        read(&mut backend).await;
        codec.write(&mut backend, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        read(&mut client).await;
        codec.write(&mut client, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        read(&mut backend).await;
        codec.write(&mut backend, &join).await.unwrap();
        session.forward().await.unwrap();
        read(&mut client).await;
        session.extension.as_mut().unwrap().ready("lobby").await;
        assert!(session.can_switch());

        // An allowed message stays signed and the session whole.
        let hello = signed_chat("hello");
        codec.write(&mut client, &hello).await.unwrap();
        let SessionEvent::Chat(chat) = session.forward().await.unwrap() else {
            panic!("signed chat was not held")
        };
        network.chat(&mut session, chat).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(read(&mut backend).await, hello);
        assert!(session.signed_chat() && !session.chat_chain_broken());

        codec.write(&mut client, &signed_chat("muted")).await.unwrap();
        let SessionEvent::Chat(chat) = session.forward().await.unwrap() else {
            panic!("signed chat was not held")
        };
        network.chat(&mut session, chat).await.unwrap();
        let notice = read(&mut client).await;
        let reason = b"You are muted.";
        assert!(
            notice.data.windows(reason.len()).any(|window| window == reason),
            "{notice:?}"
        );
        assert!(session.chat_chain_broken());

        let again = async {
            let (mut again, _) = lobby.accept().await.unwrap();
            read(&mut again).await;
            read(&mut again).await;
            codec.write(&mut again, &success).await.unwrap();
            assert_eq!(read(&mut again).await, Packet::empty(3));
            assert_eq!(read(&mut client).await, Packet::empty(0x74));
            codec.write(&mut client, &Packet::empty(0x0f)).await.unwrap();
            assert_eq!(read(&mut client).await, Packet::new(8, vec![0]));
            again
        };
        let (result, mut again) = tokio::join!(
            network.reattach(&mut session, "lobby", &mut event),
            again
        );
        assert_eq!(result.unwrap(), "lobby");
        assert!(!session.chat_chain_broken());
        assert!(!session.signed_chat());
        // The first connection is closed without the withheld message.
        assert!(
            Reader::default()
                .read(&mut backend, codec)
                .await
                .unwrap()
                .is_none()
        );
        codec.write(&mut again, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(read(&mut client).await, Packet::empty(3));
        codec.write(&mut client, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(read(&mut again).await, Packet::empty(3));
        codec.write(&mut again, &join).await.unwrap();
        session.forward().await.unwrap();
        assert_eq!(read(&mut client).await, join);
        assert!(session.can_switch());

        // Unsigned towards this login: denied and allowed messages alike
        // leave the session as it is.
        for (text, arrives) in [("muted", false), ("hello", true)] {
            let packet = signed_chat(text);
            codec.write(&mut client, &packet).await.unwrap();
            let SessionEvent::Chat(chat) = session.forward().await.unwrap() else {
                panic!("chat was not held")
            };
            network.chat(&mut session, chat).await.unwrap();
            assert!(!session.chat_chain_broken());
            if arrives {
                session.forward().await.unwrap();
                assert_eq!(read(&mut again).await, packet);
            } else {
                read(&mut client).await;
            }
        }
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn server_command_transfers_other_players_anywhere_with_permission() {
    use rift::{
        extensions::PlayerAction,
        protocol::{Codec, Handshake, NextState, Packet, ProtocolVersion, Reader, write_string},
    };
    use rift_permissions::{Actor, Change, Node, SubjectRef, Uuid};
    use tokio::{io::DuplexStream, net::TcpListener};

    async fn read<S: tokio::io::AsyncRead + Unpin>(stream: &mut S) -> Packet {
        Reader::default()
            .read(stream, Codec::default())
            .await
            .unwrap()
            .expect("packet")
    }

    fn contains_text(packet: &Packet, expected: &str) -> bool {
        packet
            .data
            .windows(expected.len())
            .any(|window| window == expected.as_bytes())
    }

    timeout(Duration::from_secs(5), async {
        let lobby = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let survival = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let vip = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let classic = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let source = format!(
            "return {{
                listeners={{public='127.0.0.1:0'}},
                backends={{
                    lobby='{}',
                    survival='{}',
                    vip='{}',
                    classic={{address='{}', version='1.12.2', translation={{'older'}}}},
                }},
                routes={{public='lobby'}},
                network={{
                    server_permission='rift.command.server',
                    access={{
                        vip={{permission='rift.server.vip'}},
                    }},
                }},
            }}",
            lobby.local_addr().unwrap(),
            survival.local_addr().unwrap(),
            vip.local_addr().unwrap(),
            classic.local_addr().unwrap(),
        );
        let config = Config::from_lua(&source, "server-others.lua").unwrap();
        let snapshot = Arc::new(Snapshot::new(config, None).unwrap());
        let authority = snapshot.extensions.permissions();
        let apply = |change| authority.apply(Actor::Cli, change).unwrap();
        let admin_bytes = [1u8; 16];
        let bob_bytes = [2u8; 16];
        let ghost_bytes = [3u8; 16];
        let admin_uuid = Uuid::from_bytes(admin_bytes);
        let ghost_uuid = Uuid::from_bytes(ghost_bytes);

        let players = snapshot.extensions.players();
        let (_bob_handle, mut bob_actions) = players.register(2, &bob_bytes, "Bob", 774, "lobby");
        apply(Change::SetNode {
            subject: SubjectRef::User(ghost_uuid),
            node: Node::meta("rift.visible-to", "vanish.see").unwrap(),
        });
        let (_ghost_handle, mut ghost_actions) =
            players.register(3, &ghost_bytes, "Hidden", 774, "lobby");

        let metrics = Metrics::default();
        let network = Network {
            snapshot: &snapshot,
            addresses: &[],
            metrics: &metrics,
        };
        let (mut client, input) = tokio::io::duplex(65536);
        let codec = Codec::default();
        let handshake = Handshake {
            protocol: 774,
            address: "play.test".into(),
            port: 25565,
            next_state: NextState::Login,
        };
        codec.write(&mut client, &handshake.packet()).await.unwrap();
        let mut session: Session<DuplexStream, TcpStream> = Session::accept(input).await.unwrap();
        session.enable_network().unwrap();
        let mut login = Vec::new();
        write_string("Admin", &mut login);
        login.extend(admin_bytes);
        codec
            .write(&mut client, &Packet::new(0, login))
            .await
            .unwrap();
        session.read_login_start().await.unwrap();
        let mut event = Connection::new("public", "127.0.0.1:1234".parse().unwrap());
        network
            .connect_initial(
                &mut session,
                &["lobby".into()],
                &mut (Instant::now() + Duration::from_secs(1)),
                &mut event,
            )
            .await
            .unwrap();
        let (mut backend, _) = lobby.accept().await.unwrap();
        read(&mut backend).await;
        read(&mut backend).await;
        let mut success = admin_bytes.to_vec();
        write_string("Admin", &mut success);
        success.push(0);
        codec
            .write(&mut backend, &Packet::new(2, success))
            .await
            .unwrap();
        session.forward().await.unwrap();
        read(&mut client).await;
        codec.write(&mut client, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        read(&mut backend).await;
        codec.write(&mut backend, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        read(&mut client).await;
        codec.write(&mut client, &Packet::empty(3)).await.unwrap();
        session.forward().await.unwrap();
        read(&mut backend).await;
        let mut join = vec![0, 0, 0, 1, 0, 1];
        write_string("minecraft:overworld", &mut join);
        join.extend([20, 8, 8, 0, 1, 0, 0]);
        write_string("minecraft:overworld", &mut join);
        join.extend([0; 8]);
        join.extend([0, 255, 0, 0, 0, 0, 63, 0]);
        codec
            .write(&mut backend, &Packet::new(0x30, join))
            .await
            .unwrap();
        session.forward().await.unwrap();
        read(&mut client).await;
        let (_admin_handle, _admin_actions) =
            players.register(1, &admin_bytes, "Admin", 774, "lobby");
        assert!(session.can_switch());

        // Without rift.command.server.others, transferring another player is
        // refused and yields no player suggestions.
        assert!(network.transfer_players(&session).is_empty());
        assert!(network.server_targets(&session, "lobby").is_empty());
        assert!(
            network
                .command(&mut session, "lobby", "server survival Bob", &mut event)
                .await
                .unwrap()
                .is_none()
        );
        let reply = read(&mut client).await;
        assert!(
            contains_text(&reply, "You do not have permission to use this command."),
            "{reply:?}"
        );
        assert!(bob_actions.try_recv().is_err());

        // Holding rift.command.server.others alone allows `/server <server> <player>`
        // even when `network.server_permission` denies self-`/server`.
        apply(Change::SetNode {
            subject: SubjectRef::User(admin_uuid),
            node: Node::permission(rift::config::SERVER_OTHERS_PERMISSION, true).unwrap(),
        });
        assert!(
            network
                .command(&mut session, "lobby", "server survival", &mut event)
                .await
                .unwrap()
                .is_none()
        );
        let reply = read(&mut client).await;
        assert!(
            contains_text(&reply, "You do not have permission to use this command."),
            "{reply:?}"
        );

        // Completions include all destinations (including current server) and
        // visible online players only.
        let mut targets = network.server_targets(&session, "lobby");
        targets.sort();
        assert_eq!(targets, ["classic", "lobby", "survival", "vip"]);
        let mut suggested_players = network.transfer_players(&session);
        suggested_players.sort();
        assert_eq!(suggested_players, ["Admin", "Bob"]);

        // Transferring an online player queues CommandTransfer and confirms.
        assert!(
            network
                .command(&mut session, "lobby", "server survival bob", &mut event)
                .await
                .unwrap()
                .is_none()
        );
        let reply = read(&mut client).await;
        assert!(
            contains_text(&reply, "Sending Bob to survival."),
            "{reply:?}"
        );
        assert_eq!(
            bob_actions.try_recv().unwrap(),
            PlayerAction::CommandTransfer("survival".into())
        );

        // Offline and hidden players are reported as not online.
        for name in ["Nobody", "Hidden"] {
            assert!(
                network
                    .command(
                        &mut session,
                        "lobby",
                        &format!("server survival {name}"),
                        &mut event,
                    )
                    .await
                    .unwrap()
                    .is_none()
            );
            let reply = read(&mut client).await;
            assert!(
                contains_text(&reply, &format!("Player {name} is not online.")),
                "{name}: {reply:?}"
            );
        }
        assert!(ghost_actions.try_recv().is_err());

        // Granting visibility lets the admin see and transfer Hidden.
        apply(Change::SetNode {
            subject: SubjectRef::User(admin_uuid),
            node: Node::permission("vanish.see", true).unwrap(),
        });
        let mut suggested_players = network.transfer_players(&session);
        suggested_players.sort();
        assert_eq!(suggested_players, ["Admin", "Bob", "Hidden"]);
        assert!(
            network
                .command(&mut session, "lobby", "server survival Hidden", &mut event)
                .await
                .unwrap()
                .is_none()
        );
        let reply = read(&mut client).await;
        assert!(
            contains_text(&reply, "Sending Hidden to survival."),
            "{reply:?}"
        );
        assert_eq!(
            ghost_actions.try_recv().unwrap(),
            PlayerAction::CommandTransfer("survival".into())
        );

        // Target already on the server.
        assert!(
            network
                .command(&mut session, "lobby", "server lobby Bob", &mut event)
                .await
                .unwrap()
                .is_none()
        );
        let reply = read(&mut client).await;
        assert!(
            contains_text(&reply, "Bob is already on lobby."),
            "{reply:?}"
        );
        assert!(bob_actions.try_recv().is_err());

        // Bob lacks network.access for `vip`, but a holder of
        // rift.command.server.others may send him there anyway.
        assert!(!snapshot.admits("vip", "Bob", Some(Uuid::from_bytes(bob_bytes))));
        assert!(
            network
                .command(&mut session, "lobby", "server vip Bob", &mut event)
                .await
                .unwrap()
                .is_none()
        );
        let reply = read(&mut client).await;
        assert!(contains_text(&reply, "Sending Bob to vip."), "{reply:?}");
        assert_eq!(
            bob_actions.try_recv().unwrap(),
            PlayerAction::CommandTransfer("vip".into())
        );

        // Unknown server and incompatible target version are rejected cleanly.
        for server in ["missing", "classic"] {
            assert!(
                network
                    .command(
                        &mut session,
                        "lobby",
                        &format!("server {server} Bob"),
                        &mut event,
                    )
                    .await
                    .unwrap()
                    .is_none()
            );
            let reply = read(&mut client).await;
            assert!(
                contains_text(&reply, &format!("{server} cannot take Bob right now.")),
                "{server}: {reply:?}"
            );
            assert!(bob_actions.try_recv().is_err());
        }

        // Draining backend is rejected cleanly.
        let mut draining_cfg = snapshot.config.clone();
        draining_cfg.draining.insert("survival".into());
        let draining_snapshot = Arc::new(Snapshot::new(draining_cfg, Some(&snapshot)).unwrap());
        let draining_network = Network {
            snapshot: &draining_snapshot,
            addresses: &[],
            metrics: &metrics,
        };
        assert!(
            draining_network
                .command(&mut session, "lobby", "server survival Bob", &mut event)
                .await
                .unwrap()
                .is_none()
        );
        let reply = read(&mut client).await;
        assert!(
            contains_text(&reply, "survival cannot take Bob right now."),
            "{reply:?}"
        );
        assert!(bob_actions.try_recv().is_err());

        // Targeting self uses the self-switch path.
        assert!(
            network
                .command(&mut session, "lobby", "server lobby Admin", &mut event)
                .await
                .unwrap()
                .is_none()
        );
        let reply = read(&mut client).await;
        assert!(
            contains_text(&reply, "You are already on lobby."),
            "{reply:?}"
        );

        // Admin lacks network.access for `vip` too: an ordinary switch never
        // connects there, while `/server vip Admin` is forced past the access
        // rule and reaches vip (whose backend then rejects the login).
        assert!(!snapshot.admits("vip", "Admin", Some(admin_uuid)));
        let vip_target = ["vip".to_owned()];
        let error = network
            .switch_for(&mut session, "lobby", &vip_target, &mut event, "command")
            .await
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::NotConnected);
        assert!(
            timeout(Duration::from_millis(10), vip.accept())
                .await
                .is_err()
        );
        let rejection = async {
            let (mut target, _) = vip.accept().await.unwrap();
            read(&mut target).await;
            read(&mut target).await;
            let rejection = rift::protocol::disconnect(
                Some(ProtocolVersion::new(774).unwrap()),
                State::Login,
                "Not whitelisted",
            )
            .unwrap();
            codec.write(&mut target, &rejection).await.unwrap();
        };
        let (switched, ()) = tokio::join!(
            network.command(&mut session, "lobby", "server vip Admin", &mut event),
            rejection
        );
        assert!(switched.unwrap().is_none());
        let reply = read(&mut client).await;
        assert!(
            contains_text(&reply, "Unable to switch servers: "),
            "{reply:?}"
        );
        assert!(session.can_switch());

        // Wildcards grant rift.command.server.others as expected.
        let mut wildcard_cfg = snapshot.config.clone();
        wildcard_cfg.backends.insert(
            "extra".into(),
            rift::routing::Backend::parse("127.0.0.1:25569")
                .unwrap()
                .with_version(ProtocolVersion::new(774).unwrap()),
        );
        let snapshot2 = Snapshot::new(wildcard_cfg, Some(&snapshot)).unwrap();
        let other = Uuid::from_bytes([9; 16]);
        assert!(!snapshot2.may_transfer_others(Some(other)));
        snapshot2
            .extensions
            .permissions()
            .apply(
                Actor::Cli,
                Change::SetNode {
                    subject: SubjectRef::User(other),
                    node: Node::permission("rift.*", true).unwrap(),
                },
            )
            .unwrap();
        assert!(snapshot2.may_transfer_others(Some(other)));
    })
    .await
    .unwrap();
}
